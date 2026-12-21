"""Read-only Jog API client, telemetry extraction, and rendering."""

from __future__ import annotations

import json
import math
import os
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Self

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

from ci_esta.ci_observability import markdown
from ci_esta.ci_observability.enrichment.primitives import format_bytes, format_seconds
from ci_esta.ci_observability.models import (
    ObservedJobV1,
    ObservedStepV1,
)
from ci_esta.ci_observability.providers.base import (
    JobEvidence,
    ProviderEvidence,
    ResourceSample,
    StepResourceEvidence,
    clip_resource_samples,
)
from ci_esta.ci_observability.providers.jog_catalog import JOG_RATES, jog_cores, jog_memory_bytes

JOG_API_URL = "https://usejog.com/api"
JOG_ADVICE_ROUTE_VERSION = "4"
JOG_RUNS_ROUTE_VERSION = "5"
JOG_BILLING_ROUTE_VERSION = "1"
MICRODOLLAR = Decimal("0.000001")
ACTIONABLE_ADVICE_KINDS = frozenset({"failing", "more-memory", "go-back", "smaller", "larger"})
JOG_COLLECT_DEADLINE_SECONDS = 12.0
JOG_REQUEST_TIMEOUT_SECONDS = 3.0
JOG_MAX_WORKERS = 4
#: Hard cap on per-job ?jobId= detail lookups so large matrices never trigger per-job API storms.
JOG_MAX_DETAIL_REQUESTS = 24
#: Abort remaining optional lookups after repeated transient transport or 5xx failures.
JOG_MAX_CONSECUTIVE_ERRORS = 2
JOG_LIST_WINDOW_BUFFER_SECONDS = 60
JOG_HISTORICAL_LIST_AGE_SECONDS = 300
JOG_FATAL_STATUS_CODES = frozenset({401, 403, 409, 429})


class JogStepResourcesV1(StepResourceEvidence):
    """Per-step host measurements from Jog's advice/runs?jobId API."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)


class JogJobTelemetryV1(JobEvidence):
    """Authoritative per-job host telemetry and charge from Jog's API."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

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
    samples: list[ResourceSample] = Field(default_factory=list)
    steps: list[JogStepResourcesV1] = Field(default_factory=list)

    @field_validator("size")
    @classmethod
    def known_size(cls, value: str) -> str:
        if value not in JOG_RATES:
            raise ValueError("Unknown Jog size")
        return value

    def resource_samples(self) -> tuple[ResourceSample, ...]:
        return tuple(self.samples)

    def step_resources(self) -> tuple[StepResourceEvidence, ...]:
        return tuple(self.steps)


class JogJobAdviceV1(BaseModel):
    """Right-sizing advice for a repository job from Jog's 30-day advice API."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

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
    if type(value) is not int:
        return None
    return (Decimal(value) * MICRODOLLAR).quantize(MICRODOLLAR)


def _nonneg_int(value: Any) -> int | None:
    if type(value) is not int or value < 0:
        return None
    return value


def _nonneg_float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    parsed = float(value)
    return parsed if math.isfinite(parsed) and parsed >= 0 else None


def _parse_iso_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


class _StagedSamples(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    cpu_samples: list[ResourceSample] = Field(default_factory=list)
    non_cpu_mem_peak: int | None = None
    non_cpu_stalls_sec: list[float | None] = Field(default_factory=list)
    non_cpu_clipped: bool = False
    malformed: bool = False
    step_misaligned: bool = False


class _ParsedSamples(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    samples: list[ResourceSample] = Field(default_factory=list)
    covered_seconds: float = 0.0
    used_core_seconds: float | None = None
    peak_cores: float | None = None
    memory_anon_peak_bytes: int | None = None
    total_io_stall_seconds: float | None = None
    clipped: bool = False
    step_misaligned: bool = False
    in_window_count: int = 0


def _align_step_number(
    step_num: int | None,
    start_s: float,
    end_s: float,
    *,
    observed_steps: dict[int, ObservedStepV1] | None,
    step_names: dict[int, str] | None,
) -> tuple[int | None, str | None, bool]:
    """Validate provider step numbers against observed GitHub steps and their 1s-precision bounds."""
    if step_num is None or step_num < 1:
        return None, None, False
    if observed_steps is not None:
        step = observed_steps.get(step_num)
        if step is None or step.conclusion == "skipped":
            return None, None, True
        # A boundary sample can span two steps. Keep it for job CPU only
        # unless it fits the claimed step within GitHub's timestamp precision.
        if step.started_at is None or step.completed_at is None:
            return None, None, True
        if start_s < step.started_at.timestamp() - 1 or end_s > step.completed_at.timestamp() + 1:
            return None, None, True
        return step_num, step.name, False
    return step_num, (step_names or {}).get(step_num), False


def _stage_raw_samples(
    raw_samples: list[Any],
    *,
    observed_steps: dict[int, ObservedStepV1] | None,
    step_names: dict[int, str] | None,
    w_start: float | None,
    w_end: float | None,
) -> _StagedSamples:
    """Convert raw Jog sample dicts to finite Unix-second values and verify step alignment."""
    has_window = w_start is not None and w_end is not None
    cpu_samples: list[ResourceSample] = []
    non_cpu_mem_peak: int | None = None
    non_cpu_stalls: list[float | None] = []
    non_cpu_clipped = False
    malformed = False
    step_misaligned = False

    for item in raw_samples:
        if not isinstance(item, dict):
            malformed = True
            continue
        start_ms = _nonneg_float(item.get("startMs"))
        end_ms = _nonneg_float(item.get("endMs"))
        if start_ms is None or end_ms is None or end_ms <= start_ms:
            malformed = True
            continue
        start_s, end_s = start_ms / 1000.0, end_ms / 1000.0
        cpu_mc = _nonneg_float(item.get("cpuMillicpus"))
        mem_bytes = _nonneg_int(item.get("memoryExcludingCacheBytes"))
        stall_usec = _nonneg_int(item.get("ioStallUsec"))

        if cpu_mc is not None:
            raw_step = _nonneg_int(item.get("stepNumber"))
            aligned_num, aligned_name, misaligned = _align_step_number(
                raw_step, start_s, end_s, observed_steps=observed_steps, step_names=step_names
            )
            step_misaligned = step_misaligned or misaligned
            cpu_samples.append(
                ResourceSample(
                    start_seconds=start_s,
                    end_seconds=end_s,
                    avg_cores=cpu_mc / 1000.0,
                    step_number=aligned_num,
                    step_name=aligned_name,
                    memory_bytes=mem_bytes,
                    io_stall_seconds=round(stall_usec / 1_000_000.0, 6) if stall_usec is not None else None,
                )
            )
            continue

        lo, hi = start_s, end_s
        if has_window:
            assert w_start is not None and w_end is not None
            lo, hi = max(start_s, w_start), min(end_s, w_end)
            if hi <= lo:
                non_cpu_clipped = True
                continue
            if lo > start_s or hi < end_s:
                non_cpu_clipped = True
        fraction = (hi - lo) / (end_s - start_s)
        if mem_bytes is not None:
            non_cpu_mem_peak = max(non_cpu_mem_peak, mem_bytes) if non_cpu_mem_peak is not None else mem_bytes
        non_cpu_stalls.append((stall_usec * fraction / 1_000_000.0) if stall_usec is not None else None)

    return _StagedSamples(
        cpu_samples=cpu_samples,
        non_cpu_mem_peak=non_cpu_mem_peak,
        non_cpu_stalls_sec=non_cpu_stalls,
        non_cpu_clipped=non_cpu_clipped,
        malformed=malformed,
        step_misaligned=step_misaligned,
    )


def _parse_resource_samples(
    raw_samples: list[Any],
    *,
    observed_steps: dict[int, ObservedStepV1] | None,
    step_names: dict[int, str] | None,
    window_start: datetime | None,
    window_end: datetime | None,
) -> _ParsedSamples:
    """Normalize Jog resource intervals via the shared canonical clipper.

    INVARIANT (I2/I3): Returned samples are strictly ordered, finite, non-overlapping,
    and within [window_start, window_end] when provided; covered_seconds and
    used_core_seconds integrate only those non-overlapping intervals.
    """
    w_start = window_start.timestamp() if window_start is not None and window_end is not None else None
    w_end = window_end.timestamp() if window_start is not None and window_end is not None else None
    if w_start is not None and w_end is not None and w_end <= w_start:
        return _ParsedSamples(clipped=bool(raw_samples))

    staged = _stage_raw_samples(
        raw_samples,
        observed_steps=observed_steps,
        step_names=step_names,
        w_start=w_start,
        w_end=w_end,
    )
    clean_samples, cpu_clipped = clip_resource_samples(staged.cpu_samples, window_start=w_start, window_end=w_end)

    covered_seconds = sum(s.duration_seconds for s in clean_samples)
    used_core_seconds = sum(s.avg_cores * s.duration_seconds for s in clean_samples) if clean_samples else None
    peak_cores = max((s.avg_cores for s in clean_samples), default=None)

    mem_candidates = [s.memory_bytes for s in clean_samples if s.memory_bytes is not None]
    if staged.non_cpu_mem_peak is not None:
        mem_candidates.append(staged.non_cpu_mem_peak)
    mem_peak = max(mem_candidates) if mem_candidates else None

    all_stalls = [s.io_stall_seconds for s in clean_samples] + staged.non_cpu_stalls_sec
    in_window_count = len(clean_samples) + len(staged.non_cpu_stalls_sec)
    total_stall = (
        sum(v for v in all_stalls if v is not None)
        if in_window_count > 0 and not staged.malformed and all(v is not None for v in all_stalls)
        else None
    )

    return _ParsedSamples(
        samples=clean_samples,
        covered_seconds=covered_seconds,
        used_core_seconds=used_core_seconds,
        peak_cores=peak_cores,
        memory_anon_peak_bytes=mem_peak,
        total_io_stall_seconds=total_stall,
        clipped=cpu_clipped or staged.non_cpu_clipped,
        step_misaligned=staged.step_misaligned,
        in_window_count=in_window_count,
    )


def _derive_steps_from_samples(samples: list[ResourceSample]) -> dict[int, JogStepResourcesV1]:
    """Aggregate normalized interval samples into per-step summaries without double counting."""
    grouped: dict[int, list[ResourceSample]] = {}
    for sample in samples:
        if sample.step_number is not None:
            grouped.setdefault(sample.step_number, []).append(sample)
    result: dict[int, JogStepResourcesV1] = {}
    for number, items in grouped.items():
        total_dur = sum(item.duration_seconds for item in items)
        if total_dur <= 0:
            continue
        avg_cores = sum(item.avg_cores * item.duration_seconds for item in items) / total_dur
        peak_cores = max(item.avg_cores for item in items)
        mem_values = [item.memory_bytes for item in items if item.memory_bytes is not None]
        stall_values = [item.io_stall_seconds for item in items]
        total_stall = round(sum(v for v in stall_values if v is not None), 3) if all(v is not None for v in stall_values) else None
        step_name = next((item.step_name for item in items if item.step_name), None)
        result[number] = JogStepResourcesV1(
            step_number=number,
            step_name=step_name,
            measured_seconds=round(total_dur, 2),
            avg_cores=round(avg_cores, 3),
            peak_cores=round(peak_cores, 3),
            memory_peak_bytes=max(mem_values) if mem_values else None,
            io_stall_seconds=total_stall,
        )
    return result


def _parse_resource_steps(
    raw_steps: Any,
    parsed_samples: _ParsedSamples,
    *,
    observed_steps: dict[int, ObservedStepV1] | None,
    step_names: dict[int, str] | None,
) -> list[JogStepResourcesV1]:
    """Merge Jog's step aggregates with per-step peaks derived from normalized samples."""
    derived = _derive_steps_from_samples(parsed_samples.samples)
    if parsed_samples.clipped or parsed_samples.step_misaligned:
        # Samples were window-clipped, de-overlapped, or had misaligned step numbers;
        # derive step totals exclusively from validated samples.
        return [derived[num] for num in sorted(derived)]

    by_number: dict[int, JogStepResourcesV1] = {}
    if isinstance(raw_steps, list):
        for entry in raw_steps:
            if not isinstance(entry, dict):
                continue
            number = _nonneg_int(entry.get("number"))
            measured_ms = _nonneg_float(entry.get("measuredMs"))
            cpu_mc = _nonneg_float(entry.get("cpuMillicpus"))
            if number is None or number < 1 or measured_ms is None or cpu_mc is None or number in by_number:
                continue
            if observed_steps is not None:
                observed = observed_steps.get(number)
                if observed is None or observed.conclusion == "skipped":
                    continue
                resolved_name: str | None = observed.name
            else:
                resolved_name = (step_names or {}).get(number)
            step_stall = _nonneg_int(entry.get("ioStallUsec"))
            from_samples = derived.get(number)
            by_number[number] = JogStepResourcesV1(
                step_number=number,
                step_name=resolved_name,
                measured_seconds=round(measured_ms / 1000.0, 2),
                avg_cores=round(cpu_mc / 1000.0, 3),
                peak_cores=from_samples.peak_cores if from_samples is not None else None,
                memory_peak_bytes=_nonneg_int(entry.get("memoryExcludingCacheBytes")),
                io_stall_seconds=round(step_stall / 1_000_000.0, 3) if step_stall is not None else None,
            )
    for number, item in derived.items():
        by_number.setdefault(number, item)
    return [by_number[num] for num in sorted(by_number)]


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
    observed_steps: Sequence[ObservedStepV1] | None = None,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
    job_id: int | None = None,
    run_attempt: int | None = None,
    source_run_id: int | None = None,
) -> JogJobTelemetryV1:
    """Parse one run entry from GET /api/orgs/{org}/advice/runs?jobId=...

    Keep the measured CPU interval, its integral, step alignment, and provenance together.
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
    load_buckets = [
        int(v)
        for v in raw_load
        if not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(float(v)) and v >= 0
    ] if isinstance(raw_load, list) else []

    steps_map = {step.number: step for step in observed_steps} if observed_steps is not None else None
    resources = payload.get("resources") if isinstance(payload.get("resources"), dict) else None
    parsed_samples = _ParsedSamples()
    anon_peak_bytes: int | None = None
    parsed_steps: list[JogStepResourcesV1] = []
    has_raw_samples = False

    if resources is not None:
        anon_peak_bytes = _nonneg_int(resources.get("memoryAtAnonPeakBytes"))
        raw_samples = resources.get("samples")
        if isinstance(raw_samples, list):
            has_raw_samples = bool(raw_samples)
            parsed_samples = _parse_resource_samples(
                raw_samples,
                observed_steps=steps_map,
                step_names=step_names,
                window_start=window_start,
                window_end=window_end,
            )
            if parsed_samples.memory_anon_peak_bytes is not None:
                anon_peak_bytes = (
                    max(anon_peak_bytes, parsed_samples.memory_anon_peak_bytes)
                    if anon_peak_bytes is not None
                    else parsed_samples.memory_anon_peak_bytes
                )
        parsed_steps = _parse_resource_steps(
            resources.get("steps"),
            parsed_samples,
            observed_steps=steps_map,
            step_names=step_names,
        )

    # If the provider supplied interval samples and NONE overlapped the job's window,
    # withhold peak_cores as well so out-of-window telemetry cannot pollute allocation peaks.
    all_samples_out_of_window = (
        has_raw_samples
        and window_start is not None
        and window_end is not None
        and parsed_samples.in_window_count == 0
    )
    peak_candidates = (
        []
        if all_samples_out_of_window
        else [v for v in (cpu_peak_cores, parsed_samples.peak_cores) if v is not None]
    )
    peak_cores = max(peak_candidates) if peak_candidates else None

    return JogJobTelemetryV1(
        provider="jog",
        job_id=job_id,
        run_attempt=run_attempt,
        source_run_id=source_run_id,
        size=size,
        covered_seconds=parsed_samples.covered_seconds,
        used_core_seconds=parsed_samples.used_core_seconds,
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
        io_stall_seconds=(
            round(parsed_samples.total_io_stall_seconds, 3)
            if parsed_samples.total_io_stall_seconds is not None
            else None
        ),
        network_rx_bytes=_nonneg_int(payload.get("networkRxBytes")),
        network_tx_bytes=_nonneg_int(payload.get("networkTxBytes")),
        samples=parsed_samples.samples,
        steps=parsed_steps,
    )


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
        matches = [
            row
            for row in runs
            if isinstance(row, dict) and type(row.get("jobId")) is int and row["jobId"] == job_id
        ]
        return matches[0] if len(matches) == 1 else None

    def list_job_runs(
        self,
        org: str,
        repo: str,
        *,
        until: str | None = None,
    ) -> tuple[list[dict[str, Any]], bool] | None:
        """Fetch one page (up to 1,000 runs, newest first) for a repository.

        Returns ``(runs, has_more)`` on 200, or ``None`` on 404 (unknown/inaccessible repo).
        List rows carry billing and peak summaries with ``resources: null``.
        """
        params = {"repo": repo}
        if until:
            params["until"] = until
        try:
            data = self._get(
                f"orgs/{org}/advice/runs",
                route_version=JOG_RUNS_ROUTE_VERSION,
                params=params,
            )
        except httpx.HTTPStatusError as exc:
            if until and exc.response.status_code == 400:
                # Guard against minor clock skew making a computed `until` appear in the future.
                data = self._get(
                    f"orgs/{org}/advice/runs",
                    route_version=JOG_RUNS_ROUTE_VERSION,
                    params={"repo": repo},
                )
            else:
                raise
        if not data:
            return None
        runs = data.get("runs")
        if not isinstance(runs, list):
            return [], False
        return [row for row in runs if isinstance(row, dict)], bool(data.get("next"))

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


def _matches_job_identity(row: dict[str, Any], job: ObservedJobV1, repository: str) -> bool:
    """INVARIANT (I4): Jog records bind to exact GitHub job_id, repo, job name, and plausible charge time."""
    if type(row.get("jobId")) is not int or row["jobId"] != job.job_id:
        return False
    if len(job.runner_labels) != 1 or job.runner_labels[0] not in JOG_RATES:
        return False
    job_meta = row.get("job")
    if isinstance(job_meta, dict):
        repo_name = job_meta.get("repo")
        if isinstance(repo_name, str) and repo_name and repo_name.casefold() != repository.casefold():
            return False
        display_name = job_meta.get("name")
        if isinstance(display_name, str) and display_name and display_name != job.name:
            return False
    raw_at = row.get("at")
    if isinstance(raw_at, str) and raw_at and job.started_at is not None:
        charged_at = _parse_iso_utc(raw_at)
        if charged_at is None or charged_at < job.started_at - timedelta(seconds=JOG_LIST_WINDOW_BUFFER_SECONDS):
            return False
    return True


def _parse_verified_job(row: dict[str, Any], job: ObservedJobV1, repository: str) -> JogJobTelemetryV1 | None:
    """Validate identity, size equivalence, units, step alignment, and window bounds for one Jog run record."""
    if not _matches_job_identity(row, job, repository):
        return None
    sample = parse_job_run_telemetry(
        row,
        observed_steps=job.steps,
        window_start=job.started_at,
        window_end=job.completed_at,
        job_id=job.job_id,
        run_attempt=job.run_attempt,
        source_run_id=job.source_run_id,
    )
    if JOG_RATES[sample.size] != JOG_RATES[job.runner_labels[0]]:
        return None
    return sample


def _index_list_rows(rows: list[dict[str, Any]]) -> tuple[dict[int, dict[str, Any]], set[int], datetime | None]:
    """Index list rows by unique integer jobId, marking duplicates ambiguous and tracking the oldest timestamp."""
    indexed: dict[int, dict[str, Any]] = {}
    ambiguous: set[int] = set()
    oldest_at: datetime | None = None
    for row in rows:
        charged_at = _parse_iso_utc(row.get("at"))
        if charged_at is not None and (oldest_at is None or charged_at < oldest_at):
            oldest_at = charged_at
        jid = row.get("jobId")
        if type(jid) is not int:
            continue
        if jid in ambiguous:
            continue
        if jid in indexed:
            del indexed[jid]
            ambiguous.add(jid)
        else:
            indexed[jid] = row
    return indexed, ambiguous, oldest_at


def _historical_list_until(jobs: list[ObservedJobV1], now: datetime) -> str | None:
    """Anchor historical replays near the run's end while leaving recent runs unanchored (avoiding future-clock 400s)."""
    completed = [job.completed_at for job in jobs if job.completed_at is not None]
    if not completed:
        return None
    latest = max(completed).astimezone(timezone.utc)
    if (now - latest).total_seconds() < JOG_HISTORICAL_LIST_AGE_SECONDS:
        return None
    target = min(
        latest + timedelta(seconds=JOG_LIST_WINDOW_BUFFER_SECONDS),
        now - timedelta(seconds=JOG_LIST_WINDOW_BUFFER_SECONDS),
    )
    return target.strftime("%Y-%m-%dT%H:%M:%SZ")


class _CollectionBudget:
    """INVARIANT (I6): Shared wall-clock deadline and circuit breaker preventing per-job API storms."""

    def __init__(self, deadline_seconds: float = JOG_COLLECT_DEADLINE_SECONDS) -> None:
        self._deadline = time.monotonic() + deadline_seconds
        self._abort = threading.Event()
        self._lock = threading.Lock()
        self._consecutive_errors = 0

    def exhausted(self) -> bool:
        return self._abort.is_set() or time.monotonic() >= self._deadline

    def record_success(self) -> None:
        with self._lock:
            self._consecutive_errors = 0

    def record_http_error(self, exc: httpx.HTTPError, *, immediate: bool = False) -> None:
        if immediate:
            self._abort.set()
            return
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in JOG_FATAL_STATUS_CODES:
            self._abort.set()
            return
        with self._lock:
            self._consecutive_errors += 1
            if self._consecutive_errors >= JOG_MAX_CONSECUTIVE_ERRORS:
                self._abort.set()


def _eligible_unique_jobs(jobs: Sequence[ObservedJobV1]) -> list[ObservedJobV1]:
    """Keep unique job IDs whose single runner label belongs to the Jog catalog."""
    unique: list[ObservedJobV1] = []
    seen_ids: set[int] = set()
    for job in jobs:
        if job.job_id in seen_ids:
            continue
        if len(job.runner_labels) != 1 or job.runner_labels[0] not in JOG_RATES:
            continue
        seen_ids.add(job.job_id)
        unique.append(job)
    return unique


def _prioritize_detail_candidates(candidates: list[ObservedJobV1]) -> list[ObservedJobV1]:
    """Order detail fetches by descending reserved core-seconds and cap at JOG_MAX_DETAIL_REQUESTS."""
    return sorted(
        candidates,
        key=lambda item: (
            -((jog_cores(item.runner_labels[0]) or 0) * (item.wall_seconds or 0.0)),
            item.job_id,
        ),
    )[:JOG_MAX_DETAIL_REQUESTS]


class JogEvidence(ProviderEvidence):
    provider = "jog"
    jobs: dict[int, JogJobTelemetryV1] = Field(default_factory=dict)
    advice: list[JogJobAdviceV1] = Field(default_factory=list)

    @classmethod
    def collect(cls, repository: str, workflow: str | None, jobs: list[ObservedJobV1]) -> Self | None:
        org = repository.partition("/")[0]
        token = load_jog_token(org)
        if not token:
            return None
        unique_jobs = _eligible_unique_jobs(jobs)
        if not unique_jobs:
            return None

        budget = _CollectionBudget(JOG_COLLECT_DEADLINE_SECONDS)
        samples: dict[int, JogJobTelemetryV1] = {}
        detail_candidates: list[ObservedJobV1] = []

        with JogApiClient(token, timeout=JOG_REQUEST_TIMEOUT_SECONDS, max_retries=0) as client:
            # Stage 1: one bounded repo list call gets billing + peaks for up to 1,000 runs
            # and avoids per-job 404/auth storms before issuing per-job sample lookups.
            until = _historical_list_until(unique_jobs, datetime.now(timezone.utc))
            try:
                listed = client.list_job_runs(org, repository, until=until)
            except httpx.HTTPError as exc:
                budget.record_http_error(exc, immediate=True)
                return None
            if listed is None:
                return None

            rows, has_more = listed
            indexed, ambiguous_ids, oldest_at = _index_list_rows(rows)
            for job in unique_jobs:
                if job.job_id in ambiguous_ids:
                    continue
                if row := indexed.get(job.job_id):
                    try:
                        parsed = _parse_verified_job(row, job, repository)
                    except (ValueError, TypeError, ArithmeticError):
                        parsed = None
                    if parsed is not None:
                        samples[job.job_id] = parsed
                        if row.get("resources") is None:
                            detail_candidates.append(job)
                elif has_more and (
                    oldest_at is None
                    or job.started_at is None
                    or oldest_at > job.started_at - timedelta(seconds=JOG_LIST_WINDOW_BUFFER_SECONDS)
                ):
                    detail_candidates.append(job)

            # Stage 2: prioritized, strictly capped per-job detail fetches for native resources.samples.
            if detail_candidates and not budget.exhausted():
                capped = _prioritize_detail_candidates(detail_candidates)

                def measure_detail(job: ObservedJobV1) -> tuple[int, JogJobTelemetryV1] | None:
                    if budget.exhausted():
                        return None
                    try:
                        row = client.get_job_run(org, job.job_id)
                        budget.record_success()
                        if not row:
                            return None
                        parsed = _parse_verified_job(row, job, repository)
                        return (job.job_id, parsed) if parsed is not None else None
                    except httpx.HTTPError as exc:
                        budget.record_http_error(exc)
                    except (ValueError, TypeError, ArithmeticError):
                        pass
                    return None

                with ThreadPoolExecutor(max_workers=JOG_MAX_WORKERS) as pool:
                    for item in pool.map(measure_detail, capped):
                        if item is not None:
                            samples[item[0]] = item[1]

            advice: list[JogJobAdviceV1] = []
            if workflow and not budget.exhausted():
                names = {job.name for job in unique_jobs if not job.parent_run_attempt}
                try:
                    advice = [
                        item
                        for item in client.get_advice(org, repository)
                        if item.job_name in names
                        and item.workflow_file
                        and Path(item.workflow_file).name == Path(workflow).name
                    ]
                except (httpx.HTTPError, ValueError, TypeError, ArithmeticError):
                    pass
            return cls(jobs=samples, advice=advice) if samples or advice else None

    def section(self, jobs: list[ObservedJobV1]) -> list[str]:
        return render_jog_section([(j, self.jobs[j.job_id]) for j in jobs if j.job_id in self.jobs], self.advice)

    def metrics(self) -> list[str]:
        return render_jog_prometheus(self.jobs)

    def memory_kills(self) -> dict[int, int]:
        return {job_id: row.memory_kills for job_id, row in self.jobs.items() if row.memory_kills > 0}
