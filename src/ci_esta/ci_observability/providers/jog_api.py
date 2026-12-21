"""Read-only Jog API client, telemetry extraction, and rendering."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from pathlib import Path
from typing import Any, Self

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ci_esta.ci_observability import markdown
from ci_esta.ci_observability.enrichment.primitives import format_bytes, format_seconds
from ci_esta.ci_observability.models import (
    ObservedJobV1,
)
from ci_esta.ci_observability.providers.base import JobEvidence, ProviderEvidence, StepResourceEvidence
from ci_esta.ci_observability.providers.jog_catalog import JOG_RATES, jog_memory_bytes

JOG_API_URL = "https://usejog.com/api"
JOG_ADVICE_ROUTE_VERSION = "4"
JOG_RUNS_ROUTE_VERSION = "5"
JOG_BILLING_ROUTE_VERSION = "1"
MICRODOLLAR = Decimal("0.000001")
ACTIONABLE_ADVICE_KINDS = frozenset({"failing", "more-memory", "go-back", "smaller", "larger"})


class JogStepResourcesV1(BaseModel):
    """Per-step host measurements from Jog's advice/runs?jobId API."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    step_number: int = Field(ge=1)
    step_name: str | None = None
    measured_seconds: float = Field(ge=0)
    avg_cores: float = Field(ge=0)
    memory_peak_bytes: int | None = Field(default=None, ge=0)
    io_stall_seconds: float | None = Field(default=None, ge=0)


class JogJobTelemetryV1(JobEvidence):
    """Authoritative per-job host telemetry and charge from Jog's API."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    size: str
    billed_seconds: float = Field(ge=0)
    outcome: str | None = None
    counted: str | None = None
    cpu_load_buckets_usec: list[int] = Field(default_factory=list)
    memory_peak_bytes: int | None = Field(default=None, ge=0)
    memory_anon_peak_bytes: int | None = Field(default=None, ge=0)
    memory_limit_bytes: int | None = Field(default=None, ge=0)
    memory_kills: int = Field(default=0, ge=0)
    disk_peak_bytes: int | None = Field(default=None, ge=0)
    io_read_bytes: int | None = Field(default=None, ge=0)
    io_write_bytes: int | None = Field(default=None, ge=0)
    io_stall_seconds: float | None = Field(default=None, ge=0)
    network_rx_bytes: int | None = Field(default=None, ge=0)
    network_tx_bytes: int | None = Field(default=None, ge=0)
    steps: list[JogStepResourcesV1] = Field(default_factory=list)

    @field_validator("size")
    @classmethod
    def known_size(cls, value: str) -> str:
        if value not in JOG_RATES:
            raise ValueError("Unknown Jog size")
        return value

    def step_resources(self) -> tuple[StepResourceEvidence, ...]:
        return tuple(
            StepResourceEvidence(
                step_number=step.step_number,
                step_name=step.step_name,
                measured_seconds=step.measured_seconds,
                avg_cores=step.avg_cores,
                memory_peak_bytes=step.memory_peak_bytes,
                io_stall_seconds=step.io_stall_seconds,
            )
            for step in self.steps
            if step.measured_seconds > 0
        )


class JogJobAdviceV1(BaseModel):
    """Right-sizing advice for a repository job from Jog's 30-day advice API."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    job_name: str
    workflow_file: str
    kind: str
    reason: str = ""
    size: str
    recommended_size: str | None = None
    title: str
    detail: str = ""
    sample_runs: int = Field(default=0, ge=0)
    median_seconds: float | None = Field(default=None, ge=0)
    after_median_seconds: float | None = Field(default=None, ge=0)
    cost_per_pass_usd: Decimal | None = Field(default=None, ge=0)
    after_cost_usd: Decimal | None = Field(default=None, ge=0)
    memory_peak_bytes: int | None = Field(default=None, ge=0)
    memory_p95_bytes: int | None = Field(default=None, ge=0)
    disk_peak_bytes: int | None = Field(default=None, ge=0)
    killed: int = Field(default=0, ge=0)


class JogBalanceSummaryV1(BaseModel):
    """Snapshot of an organization's Jog balance and free minutes."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    now: str
    balance_usd: Decimal
    running_usd: Decimal
    held_usd: Decimal
    available_usd: Decimal
    free_minutes_month: int = 0
    free_minutes_used: int = 0
    free_minutes_left: int = 0
    pocket_minutes_left: int = 0


class JogDailySpendV1(BaseModel):
    """One day of Jog charges from /api/orgs/{org}/billing/days."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    day: str
    charged_usd: Decimal
    jobs: int = Field(ge=0)


def _micro_usd(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    return (Decimal(int(value)) * MICRODOLLAR).quantize(MICRODOLLAR)


def _nonneg_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    parsed = int(value)
    return parsed if parsed >= 0 else None


def _nonneg_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    parsed = float(value)
    return parsed if parsed >= 0 else None


def load_jog_token(org: str | None = None) -> str:
    """Read a Jog PAT from environment variables or a private header file, never CLI args."""
    if "INPUT_JOG_TOKEN" in os.environ:
        return os.environ["INPUT_JOG_TOKEN"].strip()
    if value := os.environ.get("JOG_TOKEN", "").strip():
        return value
    if not org or not org.replace("-", "").isalnum():
        return ""
    config_root = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "jog"
    for filename in (f"advice-{org}.header", f"{org}.header"):
        header_path = config_root / filename
        if not header_path.is_file():
            continue
        try:
            for line in header_path.read_text(encoding="utf-8").splitlines():
                prefix, sep, rest = line.partition(":")
                if sep and prefix.strip().lower() == "authorization":
                    scheme, _, token = rest.strip().partition(" ")
                    if scheme.lower() == "bearer" and token.strip():
                        return token.strip()
        except OSError:
            continue
    return ""


def parse_job_run_telemetry(
    payload: dict[str, Any],
    *,
    step_names: dict[int, str] | None = None,
) -> JogJobTelemetryV1:
    """Parse one run entry from GET /api/orgs/{org}/advice/runs?jobId=...

    Keep the measured CPU interval and its integral together.
    """
    size = payload.get("size")
    if not isinstance(size, str):
        raise ValueError("Missing Jog size")
    seconds, cost = payload.get("seconds"), payload.get("cost")
    if type(seconds) is not int or type(cost) is not int or seconds < 0 or cost < 0:
        raise ValueError("Expected nonnegative billed seconds and microdollars")
    billed_seconds = seconds
    billed_cost = Decimal(cost) * MICRODOLLAR
    cpu_peak_mc = _nonneg_float(payload.get("cpuPeakMillicpus"))
    cpu_peak_cores = round(cpu_peak_mc / 1000.0, 3) if cpu_peak_mc is not None else None
    raw_load = payload.get("loadUsec")
    load_buckets = [int(v) for v in raw_load if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0] if isinstance(raw_load, list) else []

    resources = payload.get("resources") if isinstance(payload.get("resources"), dict) else None
    covered_seconds = 0.0
    used_core_seconds: float | None = None
    peak_cores: float | None = cpu_peak_cores
    total_io_stall_usec: int | None = None
    anon_peak_bytes: int | None = None
    parsed_steps: list[JogStepResourcesV1] = []

    if resources is not None:
        anon_peak_bytes = _nonneg_int(resources.get("memoryAtAnonPeakBytes"))
        raw_samples = resources.get("samples")
        if isinstance(raw_samples, list):
            complete_stalls = bool(raw_samples)
            stall_sum = 0
            for sample in raw_samples:
                if not isinstance(sample, dict):
                    complete_stalls = False
                    continue
                start_ms = _nonneg_float(sample.get("startMs"))
                end_ms = _nonneg_float(sample.get("endMs"))
                cpu_mc = _nonneg_float(sample.get("cpuMillicpus"))
                if start_ms is not None and end_ms is not None and end_ms > start_ms and cpu_mc is not None:
                    duration = (end_ms - start_ms) / 1000.0
                    cores = cpu_mc / 1000.0
                    covered_seconds += duration
                    used_core_seconds = (used_core_seconds or 0.0) + cores * duration
                    peak_cores = max(peak_cores, cores) if peak_cores is not None else cores
                sample_mem = _nonneg_int(sample.get("memoryExcludingCacheBytes"))
                if sample_mem is not None:
                    anon_peak_bytes = max(anon_peak_bytes, sample_mem) if anon_peak_bytes is not None else sample_mem
                stall = _nonneg_int(sample.get("ioStallUsec"))
                if stall is None:
                    complete_stalls = False
                else:
                    stall_sum += stall
            if complete_stalls:
                total_io_stall_usec = stall_sum

        raw_steps = resources.get("steps")
        if isinstance(raw_steps, list):
            for entry in raw_steps:
                if not isinstance(entry, dict):
                    continue
                number = _nonneg_int(entry.get("number"))
                measured_ms = _nonneg_float(entry.get("measuredMs"))
                cpu_mc = _nonneg_float(entry.get("cpuMillicpus"))
                if number is None or number < 1 or measured_ms is None or cpu_mc is None:
                    continue
                step_stall = _nonneg_int(entry.get("ioStallUsec"))
                parsed_steps.append(
                    JogStepResourcesV1(
                        step_number=number,
                        step_name=(step_names or {}).get(number),
                        measured_seconds=round(measured_ms / 1000.0, 2),
                        avg_cores=round(cpu_mc / 1000.0, 3),
                        memory_peak_bytes=_nonneg_int(entry.get("memoryExcludingCacheBytes")),
                        io_stall_seconds=round(step_stall / 1_000_000.0, 3) if step_stall is not None else None,
                    )
                )

    telemetry = JogJobTelemetryV1(
        size=size,
        covered_seconds=covered_seconds,
        used_core_seconds=used_core_seconds,
        peak_cores=peak_cores,
        billed_seconds=round(billed_seconds, 1),
        billed_cost_usd=billed_cost,
        outcome=str(payload["outcome"]) if payload.get("outcome") is not None else None,
        counted=str(payload["counted"]) if payload.get("counted") is not None else None,
        cpu_load_buckets_usec=load_buckets,
        memory_peak_bytes=_nonneg_int(payload.get("memoryPeakBytes")),
        memory_anon_peak_bytes=anon_peak_bytes,
        memory_limit_bytes=jog_memory_bytes(size),
        memory_kills=_nonneg_int(payload.get("memoryKills")) or 0,
        disk_peak_bytes=_nonneg_int(payload.get("diskPeakBytes")),
        io_read_bytes=_nonneg_int(payload.get("ioReadBytes")),
        io_write_bytes=_nonneg_int(payload.get("ioWriteBytes")),
        io_stall_seconds=round(total_io_stall_usec / 1_000_000.0, 3) if total_io_stall_usec is not None else None,
        network_rx_bytes=_nonneg_int(payload.get("networkRxBytes")),
        network_tx_bytes=_nonneg_int(payload.get("networkTxBytes")),
        steps=parsed_steps,
    )
    return telemetry


def parse_advice_jobs(payload: dict[str, Any]) -> list[JogJobAdviceV1]:
    """Parse GET /api/orgs/{org}/advice entries into typed models."""
    raw_jobs = payload.get("jobs")
    if not isinstance(raw_jobs, list):
        return []
    items: list[JogJobAdviceV1] = []
    for entry in raw_jobs:
        if not isinstance(entry, dict):
            continue
        job = entry.get("job") if isinstance(entry.get("job"), dict) else {}
        now = entry.get("now") if isinstance(entry.get("now"), dict) else {}
        after = entry.get("after") if isinstance(entry.get("after"), dict) else {}
        job_name = str(job.get("name") or "")
        workflow_file = str(job.get("workflowFile") or "")
        kind = str(entry.get("kind") or "")
        size = str(entry.get("size") or "")
        title = str(entry.get("title") or "")
        if not (job_name and kind and size and title):
            continue
        items.append(
            JogJobAdviceV1(
                job_name=job_name,
                workflow_file=workflow_file,
                kind=kind,
                reason=str(entry.get("reason") or ""),
                size=size,
                recommended_size=str(entry["to"]) if entry.get("to") else None,
                title=title,
                detail=str(entry.get("detail") or ""),
                sample_runs=_nonneg_int(now.get("runs")) or 0,
                median_seconds=_nonneg_float(now.get("medianSeconds")),
                after_median_seconds=_nonneg_float(after.get("medianSeconds")),
                cost_per_pass_usd=_micro_usd(now.get("costPerPass")),
                after_cost_usd=_micro_usd(after.get("cost")),
                memory_peak_bytes=_nonneg_int(entry.get("memoryPeakBytes")),
                memory_p95_bytes=_nonneg_int(entry.get("memoryP95Bytes")),
                disk_peak_bytes=_nonneg_int(entry.get("diskPeakBytes")),
                killed=_nonneg_int(entry.get("killed")) or 0,
            )
        )
    return items


class JogApiClient:
    """Thin, read-only, fail-safe client for Jog's documented REST API."""

    def __init__(
        self,
        token: str,
        *,
        timeout: float = 10.0,
        max_retries: int = 2,
        sleep: Callable[[float], None] = time.sleep,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._max_retries = max_retries
        self._sleep = sleep
        self._client = httpx.Client(
            timeout=timeout,
            trust_env=False,
            transport=transport,
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            },
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> JogApiClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _get(self, path: str, *, route_version: str, params: dict[str, str] | None = None) -> dict[str, Any] | None:
        url = f"{JOG_API_URL}/{path.lstrip('/')}"
        headers = {"Jog-Route-Version": route_version}
        for attempt in range(self._max_retries + 1):
            response = self._client.get(url, params=params, headers=headers)
            if response.status_code == 200:
                data = response.json()
                return data if isinstance(data, dict) else None
            if response.status_code == 404:
                return None
            error_code = ""
            try:
                body = response.json()
                if isinstance(body, dict):
                    error_code = str(body.get("error") or "")
            except ValueError:
                pass
            retryable = (
                response.status_code in {429, 502, 503}
                or (response.status_code == 409 and error_code == "checking")
                or (response.status_code == 412 and error_code in {"reader_changed", "installation_changed"})
            )
            if retryable and attempt < self._max_retries:
                delay = 1.0 * (attempt + 1)
                retry_after = response.headers.get("Retry-After")
                if retry_after and retry_after.isdigit():
                    delay = float(retry_after)
                    if delay > 10:
                        return None
                self._sleep(delay)
                continue
            response.raise_for_status()
        return None

    def get_job_run(self, org: str, job_id: int) -> dict[str, Any] | None:
        data = self._get(
            f"orgs/{org}/advice/runs",
            route_version=JOG_RUNS_ROUTE_VERSION,
            params={"jobId": str(job_id)},
        )
        if not data:
            return None
        runs = data.get("runs")
        if not isinstance(runs, list) or not runs:
            return None
        matches = [row for row in runs if isinstance(row, dict) and row.get("jobId") == job_id]
        return matches[0] if len(matches) == 1 else None

    def get_advice(self, org: str, repo: str, *, goal: str | None = None) -> list[JogJobAdviceV1]:
        params = {"repo": repo}
        if goal:
            params["goal"] = goal
        data = self._get(f"orgs/{org}/advice", route_version=JOG_ADVICE_ROUTE_VERSION, params=params)
        return parse_advice_jobs(data) if data else []

    def get_balance(self, org: str) -> JogBalanceSummaryV1 | None:
        data = self._get(f"orgs/{org}/billing/balance", route_version=JOG_BILLING_ROUTE_VERSION)
        if not data:
            return None
        if any(type(data.get(key)) is not int for key in ("balance", "running", "held", "available")):
            raise ValueError("Incomplete Jog balance")
        free = data.get("freeMinutes") if isinstance(data.get("freeMinutes"), dict) else {}
        pocket = free.get("pocket") if isinstance(free.get("pocket"), dict) else {}
        return JogBalanceSummaryV1(
            now=str(data.get("now") or ""),
            balance_usd=_micro_usd(data.get("balance")) or Decimal("0.000000"),
            running_usd=_micro_usd(data.get("running")) or Decimal("0.000000"),
            held_usd=_micro_usd(data.get("held")) or Decimal("0.000000"),
            available_usd=_micro_usd(data.get("available")) or Decimal("0.000000"),
            free_minutes_month=_nonneg_int(free.get("month")) or 0,
            free_minutes_used=_nonneg_int(free.get("used")) or 0,
            free_minutes_left=_nonneg_int(free.get("left")) or 0,
            pocket_minutes_left=_nonneg_int(pocket.get("left")) or 0,
        )

    def get_billing_days(self, org: str, *, from_date: str, to_date: str, tz: str = "UTC") -> list[JogDailySpendV1]:
        data = self._get(
            f"orgs/{org}/billing/days",
            route_version=JOG_BILLING_ROUTE_VERSION,
            params={"from": from_date, "to": to_date, "tz": tz},
        )
        if not data or not isinstance(data.get("days"), list):
            return []
        if any(not isinstance(day, dict) or type(day.get("charged")) is not int for day in data["days"]):
            raise ValueError("Incomplete Jog daily charges")
        return [
            JogDailySpendV1(
                day=str(item["day"]),
                charged_usd=_micro_usd(item.get("charged")) or Decimal("0.000000"),
                jobs=_nonneg_int(item.get("jobs")) or 0,
            )
            for item in data["days"]
            if isinstance(item, dict) and item.get("day")
        ]


def _format_memory(telemetry: JogJobTelemetryV1) -> str:
    peak = telemetry.memory_anon_peak_bytes if telemetry.memory_anon_peak_bytes is not None else telemetry.memory_peak_bytes
    if peak is None:
        return "unknown"
    text = format_bytes(peak)
    if telemetry.memory_limit_bytes:
        pct = peak / telemetry.memory_limit_bytes * 100
        text = f"{text} / {format_bytes(telemetry.memory_limit_bytes)} ({pct:.0f}%)"
    if telemetry.memory_kills:
        text += f" · {telemetry.memory_kills} OOM"
    return text


def render_jog_section(measured: list[tuple[ObservedJobV1, JogJobTelemetryV1]], advice: list[JogJobAdviceV1]) -> list[str]:
    """Render Jog host telemetry and right-sizing advice when Jog API data was collected."""
    actionable = [item for item in advice if item.kind in ACTIONABLE_ADVICE_KINDS]
    if not measured and not actionable:
        return []

    highlights: list[str] = []
    if measured:
        total_billed = sum((t.billed_cost_usd for _, t in measured), start=Decimal(0))
        oom_kills = sum(t.memory_kills for _, t in measured)
        highlights.append(f"{len(measured)} Jog {'job' if len(measured) == 1 else 'jobs'} measured · ${total_billed:.6f} billed before credits")
        if oom_kills:
            highlights.append(f"{oom_kills} OOM {'kill' if oom_kills == 1 else 'kills'}")
    if actionable:
        highlights.append(f"{len(actionable)} resize {'recommendation' if len(actionable) == 1 else 'recommendations'}")

    details: list[str] = []
    if measured:
        details += [
            "#### Jog host telemetry",
            "",
            "| Job (attempt) | Size | Billed | Peak CPU | Peak memory | Disk peak | I/O wait | Net RX / TX |",
            "|---|---|--:|--:|--:|--:|--:|--:|",
        ]
        for job, t in sorted(measured, key=lambda pair: (pair[1].memory_kills, pair[1].billed_cost_usd, pair[0].name), reverse=True)[:15]:
            peak_cpu = f"{t.peak_cores:.2f}" if t.peak_cores is not None else "unknown"
            io_wait = format_seconds(t.io_stall_seconds) if t.io_stall_seconds is not None else "unknown"
            net = (
                f"{format_bytes(t.network_rx_bytes)} / {format_bytes(t.network_tx_bytes)}"
                if t.network_rx_bytes is not None and t.network_tx_bytes is not None
                else "unknown"
            )
            details.append(
                f"| {markdown.cell(job.name)} ({job.run_attempt}) | {markdown.code(t.size)} | "
                f"{format_seconds(t.billed_seconds)} (${t.billed_cost_usd:.6f}) | {peak_cpu} | "
                f"{_format_memory(t)} | {format_bytes(t.disk_peak_bytes)} | {io_wait} | {net} |"
            )
        details += [
            "",
            "Jog billed amounts are micro-dollar charges before free minutes and credits. "
            "Peak memory excludes file cache when guest samples are available.",
            "",
        ]
        hot_steps = [
            (job, step)
            for job, t in measured
            for step in t.steps
            if step.measured_seconds >= 1.0
        ]
        if hot_steps:
            hot_steps.sort(key=lambda pair: (pair[1].avg_cores * pair[1].measured_seconds, pair[1].memory_peak_bytes or 0), reverse=True)
            details += [
                "#### Top Jog steps by CPU and memory",
                "",
                "| Job | Step | Measured | Avg cores | Peak memory | I/O wait |",
                "|---|---|--:|--:|--:|--:|",
            ]
            for job, step in hot_steps[:10]:
                label = step.step_name or f"step #{step.step_number}"
                io_wait = format_seconds(step.io_stall_seconds) if step.io_stall_seconds is not None else "—"
                details.append(
                    f"| {markdown.cell(job.name)} | {markdown.cell(label)} | {format_seconds(step.measured_seconds)} | "
                    f"{step.avg_cores:.2f} | {format_bytes(step.memory_peak_bytes)} | {io_wait} |"
                )
            details.append("")

    if actionable:
        details += [
            "#### Jog right-sizing advice (30-day window)",
            "",
            "| Job | Kind | Current | Suggested | Summary |",
            "|---|---|---|---|---|",
        ]
        for item in actionable[:15]:
            suggested = markdown.code(item.recommended_size) if item.recommended_size else "—"
            details.append(
                f"| {markdown.cell(item.job_name)} | {markdown.code(item.kind)} | "
                f"{markdown.code(item.size)} | {suggested} | {markdown.cell(item.title)} |"
            )
        details += [
            "",
            "Advice reflects Jog's 30-day measured window (`GET /api/orgs/{org}/advice`). "
            "Review memory headroom before shrinking a runner; Jog Max requires explicit approval.",
            "",
        ]

    return [markdown.report_section("Jog runner telemetry", highlights, details)]


def render_jog_prometheus(rows_by_id: dict[int, JogJobTelemetryV1]) -> list[str]:
    """Bounded Prometheus exposition keyed by Jog runner pool."""
    by_pool: dict[str, list[JogJobTelemetryV1]] = {}
    for row in rows_by_id.values():
        by_pool.setdefault(row.size, []).append(row)
    if not by_pool:
        return []
    lines: list[str] = []
    for pool, rows in sorted(by_pool.items()):
        pool_label = f'pool={json.dumps(pool)}'
        billed = sum((row.billed_cost_usd for row in rows), start=Decimal(0))
        lines.append(f"ci_jog_billed_cost_usd{{{pool_label}}} {float(billed):g}")
        kills = sum(row.memory_kills for row in rows)
        lines.append(f"ci_runner_memory_kills_total{{{pool_label}}} {kills}")
        mem_peaks = [
            row.memory_anon_peak_bytes if row.memory_anon_peak_bytes is not None else row.memory_peak_bytes
            for row in rows
        ]
        valid_mem = [v for v in mem_peaks if v is not None]
        if valid_mem:
            lines.append(f"ci_runner_memory_peak_bytes{{{pool_label}}} {max(valid_mem)}")
        disk_peaks = [row.disk_peak_bytes for row in rows if row.disk_peak_bytes is not None]
        if disk_peaks:
            lines.append(f"ci_runner_disk_peak_bytes{{{pool_label}}} {max(disk_peaks)}")
        for field, metric in (
            ("io_read_bytes", "ci_runner_io_read_bytes"),
            ("io_write_bytes", "ci_runner_io_write_bytes"),
            ("io_stall_seconds", "ci_runner_io_stall_seconds"),
            ("network_rx_bytes", "ci_runner_network_rx_bytes"),
            ("network_tx_bytes", "ci_runner_network_tx_bytes"),
        ):
            values = [getattr(row, field) for row in rows if getattr(row, field) is not None]
            if len(values) == len(rows):
                lines.append(f"{metric}{{{pool_label}}} {sum(values):g}")
    return lines


class JogEvidence(ProviderEvidence):
    jobs: dict[int, JogJobTelemetryV1] = Field(default_factory=dict)
    advice: list[JogJobAdviceV1] = Field(default_factory=list)

    @classmethod
    def collect(cls, repository: str, workflow: str | None, jobs: list[ObservedJobV1]) -> Self | None:
        org = repository.partition("/")[0]
        token = load_jog_token(org)
        if not token:
            return None
        # Bound optional work even for large matrices or an unavailable provider.
        deadline = time.monotonic() + 12
        with JogApiClient(token, timeout=3, max_retries=0) as client:
            def measure(job: ObservedJobV1) -> JogJobTelemetryV1 | None:
                if time.monotonic() >= deadline:
                    return None
                try:
                    row = client.get_job_run(org, job.job_id)
                    if not row:
                        return None
                    sample = parse_job_run_telemetry(row, step_names={s.number: s.name for s in job.steps})
                    if JOG_RATES[sample.size] == JOG_RATES[job.runner_labels[0]]:
                        return sample
                except (httpx.HTTPError, ValueError, TypeError, ArithmeticError):
                    pass
                return None

            with ThreadPoolExecutor(max_workers=4) as pool:
                samples = {job.job_id: row for job, row in zip(jobs, pool.map(measure, jobs), strict=True)
                           if row is not None}
            advice = []
            if workflow and time.monotonic() < deadline:
                names = {job.name for job in jobs if not job.parent_run_attempt}
                try:
                    advice = [item for item in client.get_advice(org, repository)
                              if item.job_name in names and item.workflow_file
                              and Path(item.workflow_file).name == Path(workflow).name]
                except (httpx.HTTPError, ValueError, TypeError, ArithmeticError):
                    pass
            return cls(jobs=samples, advice=advice) if samples or advice else None

    def section(self, jobs: list[ObservedJobV1]) -> list[str]:
        return render_jog_section([(j, self.jobs[j.job_id]) for j in jobs if j.job_id in self.jobs], self.advice)

    def metrics(self) -> list[str]:
        return render_jog_prometheus(self.jobs)
