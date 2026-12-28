"""End-to-end tests for Jog pricing, API telemetry, caching, adoption, and CLI support."""

from __future__ import annotations

import html
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pytest
import yaml

from ci_esta import adoption
from ci_esta.ci_observability import allocation
from ci_esta.ci_observability.action import ActionConfig, run
from ci_esta.ci_observability.github import GitHubActionsClient
from ci_esta.ci_observability.impact import ImpactComparison, RunReference, collect_impact, render_impact
from ci_esta.ci_observability.models import (
    CiObservabilityReportV1,
    CommitStatusGateSelectorV1,
    GateKind,
    GitHubCommitStatusV1,
    GitHubJobV1,
    GitHubRunV1,
    GitHubStepV1,
    RunnerSkuRateV1,
)
from ci_esta.ci_observability.pricing import (
    estimate_job_cost,
)
from ci_esta.ci_observability.providers import (
    EXTENSION,
    read_evidence,
    read_job_evidence,
    read_job_samples,
    read_job_step_resources,
)
from ci_esta.ci_observability.providers import jog_api as jog_api_module
from ci_esta.ci_observability.providers.base import ResourceSample, StepResourceEvidence
from ci_esta.ci_observability.providers.jog_api import (
    JOG_MAX_CONSECUTIVE_ERRORS,
    JOG_MAX_DETAIL_REQUESTS,
    JogApiClient,
    JogEvidence,
    load_jog_token,
    parse_job_run_telemetry,
)
from ci_esta.ci_observability.providers.jog_catalog import (
    JOG_RATES,
    jog_cores,
    jog_memory_bytes,
)
from ci_esta.ci_observability.providers.jog_cli import main as jog_cli_main
from ci_esta.ci_observability.report import _observe_job, _runner_cost, build_report, render_markdown
from ci_esta.measurements import CacheMeasurement, CacheOperationMeasurement
from tests.ci_observability.builders import RECORDED_AT
from tests.ci_observability.efficiency_builders import report as efficiency_report
from tests.ci_observability.run_history_fixtures import usual_run_time  # noqa: F401  (autouse)

HEAD_SHA = "a" * 40


def _mock_jog_client(handler):
    """Forward production kwargs (such as max_retries=0 and timeout) while swapping only HTTP transport."""
    return lambda token, **kw: JogApiClient(token, transport=httpx.MockTransport(handler), **kw)


def _jog_report(
    labels: list[str],
    *,
    runner_name: str | None = "jog-abc123",
    seconds: int = 61,
    rates: list[RunnerSkuRateV1] = (),
    public: bool | None = None,
    pricing_plugins: tuple[str, ...] = ("auto",),
):
    run_meta = GitHubRunV1(
        id=501,
        run_attempt=1,
        head_sha=HEAD_SHA,
        name="CI",
        status="completed",
        created_at=RECORDED_AT,
        run_started_at=RECORDED_AT,
    )
    if public is not None:
        run_meta = GitHubRunV1.model_validate({**run_meta.model_dump(), "repository": {"private": not public}})
    completed = RECORDED_AT + timedelta(seconds=seconds)
    job = GitHubJobV1(
        id=9001,
        name="Tests",
        run_attempt=1,
        status="completed",
        conclusion="success",
        labels=labels,
        runner_name=runner_name,
        started_at=RECORDED_AT,
        completed_at=completed,
    )
    return build_report(
        repository="gigaverse-app/example",
        pull_request_number=1,
        run=run_meta,
        latest_jobs=[job],
        billing_jobs=[job],
        commit_statuses=[],
        gate_selectors=[],
        observed_at=completed,
        runner_sku_rates=list(rates),
        pricing_plugins=pricing_plugins,
    )


@pytest.mark.parametrize(
    ("label", "cores", "price"),
    [
        ("jog", 2, "0.0012"),
        ("jog-2vcpu", 2, "0.0012"),
        ("jog-4vcpu", 4, "0.0024"),
        ("jog-8vcpu", 8, "0.0044"),
        ("jog-16vcpu", 16, "0.0088"),
        ("jog-32vcpu", 32, "0.0176"),
        ("jog-max", 2, "0.0024"),
        ("jog-max-2vcpu", 2, "0.0024"),
        ("jog-max-4vcpu", 4, "0.0048"),
        ("jog-max-8vcpu", 8, "0.0088"),
        ("jog-max-16vcpu", 16, "0.0176"),
        ("jog-max-32vcpu", 32, "0.0352"),
    ],
)
def test_all_twelve_jog_and_jog_max_labels_auto_price_and_size(label: str, cores: int, price: str) -> None:
    assert jog_cores(label) == cores
    assert jog_memory_bytes(label) == cores * 4 * 1024**3
    measured = _jog_report([label], runner_name="jog-vm-42", seconds=60, public=True)
    cost = measured.runner_cost
    assert cost.estimated_cost_usd == Decimal(price)
    assert cost.rounding_waste_seconds == 0.0
    assert cost.by_sku[0].usd_per_minute == Decimal(price)
    assert cost.by_sku[0].rounding_waste_seconds == 0.0


def test_auto_mode_requires_verified_jog_runner_name_while_explicit_modes_override() -> None:
    # Unverified self-hosted runner using a jog label stays unpriced in auto mode.
    unverified = _jog_report(["jog-8vcpu"], runner_name="my-custom-box", pricing_plugins=("auto",))
    assert unverified.runner_cost.estimated_cost_usd is None
    # Explicit pricing_plugins=("jog",) prices without runner_name.
    forced = _jog_report(["jog-8vcpu"], runner_name=None, pricing_plugins=("jog",))
    assert forced.runner_cost.estimated_cost_usd == Decimal("0.004474")
    # Explicit pricing_plugins=() disables built-in Jog catalog even for jog-* runner_name.
    disabled = _jog_report(["jog-8vcpu"], runner_name="jog-vm-1", pricing_plugins=())
    assert disabled.runner_cost.estimated_cost_usd is None
    # Multi-label or unknown sizes stay unpriced.
    for labels in (["self-hosted", "jog"], ["jog-64vcpu"]):
        assert _jog_report(labels, runner_name="jog-vm-1", pricing_plugins=("jog",)).runner_cost.estimated_cost_usd is None


def test_mixed_jog_and_github_billing_keeps_per_second_and_per_minute_separate() -> None:
    base = _jog_report(["jog-8vcpu"], runner_name="jog-vm-1", seconds=61).billing_jobs[0]
    short_jog = base.model_copy(update={"job_id": 1, "wall_seconds": 1.0, "rounded_minutes": 1, "rounding_waste_seconds": 59.0, "run_attempt": 1})
    retry_jog = base.model_copy(update={"job_id": 2, "wall_seconds": 61.0, "rounded_minutes": 2, "rounding_waste_seconds": 59.0, "run_attempt": 2})
    gh_job = base.model_copy(update={"job_id": 3, "runner_labels": ["ubuntu-latest"], "runner_name": "GitHub Actions 1", "wall_seconds": 61.0, "rounded_minutes": 2, "rounding_waste_seconds": 59.0})

    cost = _runner_cost([short_jog, retry_jog, gh_job], [], repository_private=True, pricing_plugins=("auto",))
    assert cost.estimated_cost_usd == Decimal("0.000074") + Decimal("0.004474") + Decimal("0.012")
    # Only the GitHub minute-billed job contributes rounding waste.
    assert cost.rounding_waste_seconds == 59.0
    # Caller override still wins over Jog catalog.
    override = RunnerSkuRateV1(sku="private", runner_label="jog-8vcpu", usd_per_minute=Decimal("0.02"))
    assert _runner_cost([retry_jog], [override], pricing_plugins=("auto",)).estimated_cost_usd == Decimal("0.04")


def test_pure_jog_markdown_shows_raw_time_microdollar_cost_and_jog_citation() -> None:
    measured = _jog_report(["jog-8vcpu"], runner_name="jog-vm-9", seconds=61)
    rendered = render_markdown(measured)
    assert "<summary>Runners: 1m 1s of runner time, under $0.01 estimated</summary>" in rendered
    assert "$0.004474" in rendered
    assert "[Jog pricing](https://usejog.com/docs/pricing/)" in rendered
    assert "per second" in rendered
    assert "save 1 min" not in rendered
    assert "| job | runner labels | runner / group | attempt | wall | cost |" in rendered


def test_jog_api_client_headers_retries_and_telemetry_parsing() -> None:
    calls: list[tuple[str, str]] = []
    attempt_counter = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.url.path, request.headers.get("Jog-Route-Version", "")))
        assert request.headers["Authorization"] == "Bearer jog_pat_secret"
        if request.url.path.endswith("/advice/runs"):
            if request.url.params.get("jobId") == "99999":
                return httpx.Response(404, json={"error": "not_found"})
            if request.url.params.get("jobId") == "88888":
                return httpx.Response(200, json={"runs": [{"jobId": 9001, "size": "jog-8vcpu"}]})
            attempt_counter["n"] += 1
            if attempt_counter["n"] == 1:
                return httpx.Response(429, json={"error": "paced"}, headers={"Retry-After": "1"})
            return httpx.Response(
                200,
                json={
                    "runs": [
                        {
                            "jobId": 9001,
                            "size": "jog-8vcpu",
                            "seconds": 61,
                            "cost": 4474,
                            "outcome": "passed",
                            "counted": "counted",
                            "cpuPeakMillicpus": 5200,
                            "loadUsec": [10_000_000, 0, 0, 0, 20_000_000, 0, 0, 30_000_000],
                            "memoryPeakBytes": 8 * 1024**3,
                            "diskPeakBytes": 12 * 1024**3,
                            "ioReadBytes": 500 * 1024**2,
                            "ioWriteBytes": 200 * 1024**2,
                            "networkRxBytes": 120 * 1024**2,
                            "networkTxBytes": 30 * 1024**2,
                            "memoryKills": 0,
                            "resources": {
                                "memoryAtAnonPeakBytes": 4 * 1024**3,
                                "samples": [
                                    {"startMs": 0, "endMs": 30000, "cpuMillicpus": 4000, "memoryExcludingCacheBytes": 3 * 1024**3, "ioStallUsec": 500_000},
                                    {"startMs": 30000, "endMs": 60000, "cpuMillicpus": 2000, "memoryExcludingCacheBytes": 4 * 1024**3, "ioStallUsec": 250_000},
                                ],
                                "steps": [
                                    {"number": 2, "measuredMs": 45000, "cpuMillicpus": 3500, "memoryExcludingCacheBytes": 4 * 1024**3, "ioStallUsec": 600_000},
                                ],
                            },
                        }
                    ]
                },
            )
        if request.url.path.endswith("/advice"):
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {
                            "kind": "smaller",
                            "reason": "cost",
                            "size": "jog-8vcpu",
                            "to": "jog-4vcpu",
                            "title": "Move to jog-4vcpu to save 40%",
                            "detail": "Peak CPU 3.2 cores",
                            "job": {"repo": "gigaverse-app/example", "workflowFile": "ci.yml", "name": "Tests"},
                            "now": {"runs": 15, "medianSeconds": 61, "costPerPass": 4474},
                            "after": {"size": "jog-4vcpu", "medianSeconds": 68, "cost": 2720},
                            "memoryPeakBytes": 4 * 1024**3,
                            "killed": 0,
                        }
                    ]
                },
            )
        return httpx.Response(404, json={"error": "not_found"})

    sleeps: list[float] = []
    with JogApiClient("jog_pat_secret", transport=httpx.MockTransport(handler), sleep=sleeps.append) as client:
        run_payload = client.get_job_run("gigaverse-app", 9001)
        advice = client.get_advice("gigaverse-app", "gigaverse-app/example")
        assert client.get_job_run("gigaverse-app", 99999) is None
        assert client.get_job_run("gigaverse-app", 88888) is None

    assert sleeps == [1.0]
    assert ("/api/orgs/gigaverse-app/advice/runs", "5") in calls
    assert ("/api/orgs/gigaverse-app/advice", "4") in calls
    assert run_payload is not None
    telemetry = parse_job_run_telemetry(run_payload, step_names={2: "Run pytest"})
    assert telemetry.billed_cost_usd == Decimal("0.004474")
    assert telemetry.memory_limit_bytes == 32 * 1024**3
    assert telemetry.io_stall_seconds == 0.75
    assert telemetry.steps[0].step_name == "Run pytest"
    assert telemetry.covered_seconds == 60.0
    assert telemetry.used_core_seconds == pytest.approx(180.0)
    assert telemetry.peak_cores == pytest.approx(5.2)
    assert len(advice) == 1 and advice[0].recommended_size == "jog-4vcpu"


@pytest.mark.parametrize("failure", [None, "incomplete", "mismatched", "offline"])
def test_action_run_enriches_jog_telemetry_advice_and_prometheus(tmp_path: Path, failure: str | None) -> None:
    start = RECORDED_AT
    end = start + timedelta(seconds=61)
    start_ms = int(start.timestamp() * 1000)
    jog_requests: list[str] = []

    def jog_handler(request: httpx.Request) -> httpx.Response:
        jog_requests.append(str(request.url))
        if request.url.path.endswith("/advice/runs"):
            if failure == "offline":
                raise httpx.ConnectTimeout("unavailable")
            if failure:
                sample = {"jobId": 77, "seconds": 60, "size": "jog-8vcpu"}
                if failure == "mismatched":
                    sample.update(size="jog-16vcpu", cost=8800)
                return httpx.Response(200, json={"runs": [sample]})
            return httpx.Response(
                200,
                json={
                    "runs": [
                        {
                            "jobId": 77,
                            "job": {"repo": "gigaverse-app/example", "workflowFile": "ci.yml", "name": "Tests"},
                            "at": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            "size": "jog-8vcpu",
                            "seconds": 60,
                            "cost": 4400,
                            "cpuPeakMillicpus": 6100,
                            "memoryPeakBytes": 10 * 1024**3,
                            "diskPeakBytes": 9 * 1024**3,
                            "ioReadBytes": 100_000_000,
                            "ioWriteBytes": 50_000_000,
                            "networkRxBytes": 20_000_000,
                            "networkTxBytes": 5_000_000,
                            "memoryKills": 1,
                            "resources": {
                                "memoryAtAnonPeakBytes": 7 * 1024**3,
                                "samples": [
                                    {
                                        "startMs": start_ms,
                                        "endMs": start_ms + 60_000,
                                        "stepNumber": 1,
                                        "cpuMillicpus": 3000,
                                        "memoryExcludingCacheBytes": 7 * 1024**3,
                                        "ioStallUsec": 1_200_000,
                                    },
                                ],
                                "steps": [
                                    {"number": 1, "measuredMs": 55000, "cpuMillicpus": 3200, "memoryExcludingCacheBytes": 7 * 1024**3, "ioStallUsec": 1_000_000},
                                ],
                            },
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "jobs": [
                    {
                        "kind": "more-memory",
                        "reason": "killed",
                        "size": "jog-8vcpu",
                        "to": "jog-16vcpu",
                        "title": "OOM kill observed; move to jog-16vcpu",
                        "job": {"repo": "gigaverse-app/example", "workflowFile": "ci.yml", "name": "Tests"},
                        "now": {"runs": 5, "medianSeconds": 60},
                        "killed": 1,
                    },
                    {
                        "kind": "smaller",
                        "size": "jog-8vcpu",
                        "to": "jog-4vcpu",
                        "title": "Unrelated job should be filtered out",
                        "job": {"repo": "gigaverse-app/example", "workflowFile": "other.yml", "name": "Tests"},
                        "now": {"runs": 10, "medianSeconds": 30},
                    },
                ]
            },
        )

    run_meta = GitHubRunV1(
        id=123,
        path=".github/workflows/ci.yml",
        name="CI",
        run_attempt=1,
        status="completed",
        conclusion="success",
        created_at=start,
        run_started_at=start,
        head_sha=HEAD_SHA,
    )
    job = GitHubJobV1(
        id=77,
        name="Tests",
        run_attempt=1,
        status="completed",
        conclusion="success",
        started_at=start,
        completed_at=end,
        labels=["jog-8vcpu"],
        runner_name="jog-live-77",
        steps=[GitHubStepV1(number=1, name="Run suite", status="completed", conclusion="success", started_at=start, completed_at=end)],
    )
    status = GitHubCommitStatusV1(context="required", state="success", created_at=start, updated_at=end)
    config = ActionConfig(
        repository="gigaverse-app/example",
        github_token="gh-secret",
        api_url="https://api.github.test",
        run_id=123,
        run_attempt=1,
        commit_sha=HEAD_SHA,
        pull_request_number=None,
        gate_selectors=[CommitStatusGateSelectorV1(kind=GateKind.COMMIT_STATUS, context="required")],
        repository_signals=[],
        extensions={},
        report_output=tmp_path / "report.json",
        markdown_output=tmp_path / "report.md",
        prometheus_output=tmp_path / "report.prom",
        post_sticky=False,
        append_summary=False,
        pricing_plugins=("jog",),
    )

    with (
        patch.dict(os.environ, {"INPUT_JOG_TOKEN": "jog_pat_never_leaked"}),
        patch.object(GitHubActionsClient, "get_run", return_value=run_meta),
        patch.object(GitHubActionsClient, "list_jobs", return_value=[job]),
        patch.object(GitHubActionsClient, "list_commit_statuses", return_value=[status]),
        patch.object(jog_api_module, "JogApiClient", side_effect=_mock_jog_client(jog_handler)),
    ):
        assert run(config, end) == 0

    report_text = config.report_output.read_text(encoding="utf-8")
    md = config.markdown_output.read_text(encoding="utf-8")
    prom = config.prometheus_output.read_text(encoding="utf-8")
    assert "jog_pat_never_leaked" not in report_text
    assert "jog_pat_never_leaked" not in md
    assert "jog_pat_never_leaked" not in prom

    data = json.loads(report_text)
    if failure:
        assert data["runner_cost"]["estimated_cost_usd"] == "0.004474"
        assert data["billing_jobs"][0]["cpu_allocation"]["used_core_seconds"] is None
        assert "ci_jog_billed_cost_usd" not in prom
        if failure == "offline":
            # Circuit breaker stops after the single failed list request.
            assert len(jog_requests) == 1
        return
    # Authoritative Jog billed charge ($0.004400) wins over 61s catalog estimate ($0.004474).
    assert data["runner_cost"]["estimated_cost_usd"] == "0.004400"
    assert data["billing_jobs"][0]["cpu_allocation"]["used_core_seconds"] == pytest.approx(180.0)
    advice = data["extensions"]["ci-esta.runner-providers"]["jog"]["advice"]
    assert len(advice) == 1 and advice[0]["job_name"] == "Tests"
    # Verify generic offline evidence hooks replay native samples and step peak cores.
    replayed = CiObservabilityReportV1.model_validate_json(report_text)
    replayed_samples = read_job_samples(replayed, 77)
    replayed_steps = read_job_step_resources(replayed, 77)
    assert len(replayed_samples) == 1
    assert replayed_samples[0].step_name == "Run suite"
    assert replayed_samples[0].avg_cores == pytest.approx(3.0)
    assert len(replayed_steps) == 1
    assert replayed_steps[0].peak_cores == pytest.approx(3.0)
    assert "Jog runner telemetry" in md
    assert "1 OOM kill" in md
    assert "Run suite" in md
    assert "Move to" not in md and "OOM kill observed; move to jog-16vcpu" in html.unescape(md)
    assert 'ci_jog_billed_cost_usd{pool="jog-8vcpu"} 0.0044' in prom
    assert 'ci_runner_memory_kills_total{pool="jog-8vcpu"} 1' in prom
    assert 'ci_runner_memory_peak_bytes{pool="jog-8vcpu"}' in prom
    assert 'ci_runner_io_stall_seconds{pool="jog-8vcpu"} 1.2' in prom


def test_jog_cpu_measurement_works_without_jog_token_via_measure_runner_cpu() -> None:
    action_yml = yaml.safe_load(Path("actions/measure-runner-cpu/action.yml").read_text())
    assert "startsWith(runner.name, 'jog-')" in action_yml["runs"]["post-if"]
    snapshot_js = Path("actions/measure-runner-cpu/snapshot.cjs").read_text()
    assert ".startsWith('jog-')" in snapshot_js

    start = datetime(2026, 12, 20, tzinfo=UTC)
    end = start + timedelta(seconds=50)
    job = _observe_job(
        GitHubJobV1(
            id=11,
            name="compile",
            labels=["jog-8vcpu"],
            runner_name="jog-abc",
            status="completed",
            started_at=start,
            completed_at=end,
            steps=[
                GitHubStepV1(number=1, name="Measure runner CPU", status="completed", started_at=start, completed_at=start + timedelta(seconds=2)),
                GitHubStepV1(number=2, name="Post Measure runner CPU", status="completed", started_at=end - timedelta(seconds=1), completed_at=end),
            ],
        ),
        start,
        end,
    )
    epoch_ms = int(start.timestamp() * 1000)
    log = f"2026-12-20T00:00:49Z [ci-esta-job-cpu] start_ms={epoch_ms + 500} end_ms={epoch_ms + 49000} used_usec=90000000"
    (row,) = allocation.collect([job], [], "http://unused-prom", "arc-runners", pricing_plugins=("auto",), read_job_log=Mock(return_value=log))
    assert row.cpu_allocation is not None
    assert row.cpu_allocation.cores == 8
    assert row.cpu_allocation.used_core_seconds == pytest.approx(90.0)


def test_setup_cached_uv_and_bun_optimize_jog_caching_and_report_tier_size(tmp_path: Path) -> None:
    uv_action = yaml.safe_load(Path("actions/setup-cached-uv/action.yml").read_text())
    steps = uv_action["runs"]["steps"]
    jog_restore_idx = next(i for i, s in enumerate(steps) if s.get("id") == "jog-restore")
    restore_idx = next(i for i, s in enumerate(steps) if s.get("id") == "restore")
    setup_uv_idx = next(i for i, s in enumerate(steps) if s.get("uses", "").startswith("astral-sh/setup-uv@"))
    assert jog_restore_idx < setup_uv_idx and restore_idx < setup_uv_idx
    assert "cache-hit != 'true'" in steps[setup_uv_idx]["with"]["enable-cache"]
    assert "default_branch" in steps[setup_uv_idx]["with"]["save-cache"]
    assert steps[jog_restore_idx]["uses"] == "usejog/cache/restore@v1.0.1"

    bun_action = yaml.safe_load(Path("actions/setup-cached-bun/action.yml").read_text())
    bun_steps = bun_action["runs"]["steps"]
    assert any(s.get("uses") == "usejog/cache/restore@v1.0.1" for s in bun_steps)
    assert "inputs.cache-downloads == 'auto' && !startsWith(runner.name, 'jog-')" in next(
        s for s in bun_steps if s.get("id") == "restore"
    )["if"]

    # Record and render Jog cache tier + compressed size through record_measurement.py and efficiency.py.
    event_file = tmp_path / "event.json"
    event_file.write_text("{}")
    gh_out = tmp_path / "out.txt"
    env = {
        **os.environ,
        "GITHUB_EVENT_PATH": str(event_file),
        "GITHUB_RUN_ID": "431",
        "GITHUB_RUN_ATTEMPT": "2",
        "GITHUB_SHA": HEAD_SHA,
        "GITHUB_JOB": "Tests",
        "RUNNER_TEMP": str(tmp_path),
        "GITHUB_OUTPUT": str(gh_out),
        "MEASUREMENT_SCOPE": ".:abc",
        "CACHE_ENABLED": "true",
        "CACHE_RESTORE_OUTCOME": "success",
        "CACHE_HIT": "true",
        "CACHE_USABLE": "true",
        "CACHE_SYNC_SECONDS": "1.2",
        "CACHE_SOURCE": "host",
        "CACHE_SIZE_BYTES": str(184 * 1024**2),
        "CACHE_MATCHED_SCOPE": "refs/heads/main",
    }
    subprocess.run([sys.executable, str(Path("scripts/ci/record_measurement.py").resolve()), "cache"], env=env, check=True)
    recorded_path = Path(dict(line.split("=", 1) for line in gh_out.read_text().splitlines())["measurement-path"])
    cache_item = CacheMeasurement.model_validate_json(recorded_path.read_text())
    assert cache_item.cache_source == "host"
    assert cache_item.cache_size_bytes == 184 * 1024**2

    op_item = CacheOperationMeasurement(
        run_id=431,
        run_attempt=2,
        head_sha=HEAD_SHA,
        job="Tests",
        scope="Bun dependencies",
        cache_kind="download",
        outcome="exact-hit",
        restore_seconds=0.8,
        sync_seconds=0.4,
        sync_outcome="success",
        cache_source="peer",
        cache_size_bytes=42 * 1024**2,
    )
    sticky = render_markdown(efficiency_report().model_copy(update={"measurements": [cache_item, op_item]}))
    assert "| `Tests` | hit | host | 184 MiB |" in sticky
    assert "| `Tests` | `Bun dependencies` | download | exact-hit | peer | 42 MiB |" in sticky


def test_adoption_detects_jog_misconfigurations_without_false_positives(tmp_path: Path) -> None:
    wf_dir = tmp_path / ".github" / "workflows"
    wf_dir.mkdir(parents=True)
    (wf_dir / "ci.yml").write_text(
        """
name: CI
on: [pull_request]
jobs:
  bad_multi:
    runs-on: [self-hosted, jog]
    steps:
      - run: pytest
  bad_docker:
    runs-on: jog-8vcpu
    steps:
      - uses: docker/setup-buildx-action@v3
        with:
          driver: docker-container
      - uses: docker/build-push-action@v6
        with:
          cache-from: type=gha
          cache-to: type=gha,mode=max
  bad_pkg_cache:
    runs-on: jog
    steps:
      - uses: actions/cache@v5
        with:
          path: |
            ~/.cache/pip
            ~/.npm
          key: pkgs
  ok_pinned_buildx:
    runs-on: jog-4vcpu
    steps:
      - uses: docker/setup-buildx-action@v3
        with:
          version: v0.19.0
          driver: docker-container
      - uses: docker/build-push-action@v6
        with:
          platforms: linux/amd64,linux/arm64
          cache-from: type=gha
  ok_custom_registry_cache:
    runs-on: jog
    env:
      PIP_INDEX_URL: https://private.example/simple
    steps:
      - uses: actions/cache@v5
        with:
          path: ~/.cache/pip
          key: private-pip
"""
    )
    report = adoption.inspect(tmp_path)
    by_id = {item.id: item.advice for item in report.suggestions}
    assert "jog-single-label" in by_id and "bad_multi" in by_id["jog-single-label"]
    assert "jog-docker-container-driver" in by_id and "bad_docker" in by_id["jog-docker-container-driver"]
    assert "jog-docker-gha-cache" in by_id and "bad_docker" in by_id["jog-docker-gha-cache"]
    assert "jog-redundant-package-cache" in by_id and "bad_pkg_cache" in by_id["jog-redundant-package-cache"]
    # Verify zero false positives on pinned buildx / multi-platform / custom registry.
    jog_advice = " ".join(advice for id, advice in by_id.items() if id.startswith("jog-"))
    assert "ok_pinned_buildx" not in jog_advice
    assert "ok_custom_registry_cache" not in jog_advice
    rendered = adoption.render(report)
    assert "jog: jog-8vcpu" in rendered
    assert "ci-esta jog advice" in rendered


def test_impact_cost_metric_compares_github_against_jog() -> None:
    start = RECORDED_AT
    end = start + timedelta(seconds=100)
    before_run = GitHubRunV1(id=10, name="Type Check", workflow_id=5, run_attempt=1, status="completed", conclusion="success", created_at=start, run_started_at=start, head_sha=HEAD_SHA, repository={"private": True})
    after_run = before_run.model_copy(update={"id": 11})
    gh_job = GitHubJobV1(id=1, name="basedpyright", run_attempt=1, status="completed", conclusion="success", started_at=start, completed_at=end, labels=["8vcpu-runner"], runner_name="GitHub Actions 4")
    jog_job = gh_job.model_copy(update={"id": 2, "labels": ["jog-8vcpu"], "runner_name": "jog-abc"})

    class FakeClient:
        def get_run(self, run_id: int, *, run_attempt: int):
            return before_run if run_id == 10 else after_run

        def list_jobs(self, run_id: int, *, include_all_attempts: bool, run_attempt: int):
            return [gh_job] if run_id == 10 else [jog_job]

    req = ImpactComparison(
        label="Type-check compute cost",
        metric="cost",
        before=RunReference(run_id=10, run_attempt=1, head_sha=HEAD_SHA),
        after=RunReference(run_id=11, run_attempt=1, head_sha=HEAD_SHA),
        job="basedpyright",
        context="8vcpu GitHub vs jog-8vcpu on identical commit",
    )
    results = collect_impact(
        FakeClient(),
        [req],
        rates=[RunnerSkuRateV1(sku="linux_8_core", runner_label="8vcpu-runner")],
    )
    assert results[0].error is None
    assert results[0].before_usd == Decimal("0.044")
    assert results[0].after_usd == Decimal("0.007334")
    table = render_impact(results, "gigaverse-app/example")
    assert "$0.044" in table and "$0.007334" in table and "83.3%" in table


def test_jog_cli_advice_and_balance_read_header_file_without_leaking_token(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.delenv("JOG_TOKEN", raising=False)
    monkeypatch.delenv("INPUT_JOG_TOKEN", raising=False)
    jog_dir = tmp_path / "jog"
    jog_dir.mkdir()
    (jog_dir / "advice-acme.header").write_text("Authorization: Bearer jog_pat_header_token\n", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    assert load_jog_token("acme") == "jog_pat_header_token"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["Authorization"] == "Bearer jog_pat_header_token"
        if request.url.path.endswith("/advice"):
            return httpx.Response(200, json={"jobs": [{"kind": "smaller", "size": "jog-8vcpu", "to": "jog-4vcpu", "title": "Save 45%", "job": {"name": "pytest", "workflowFile": "ci.yml"}, "now": {"runs": 12}}]})
        if request.url.path.endswith("/billing/balance"):
            return httpx.Response(200, json={"now": "2026-12-20T00:00:00Z", "balance": 50_000_000, "running": 100_000, "held": 0, "available": 49_900_000, "freeMinutes": {"month": 5000, "used": 1200, "left": 3800}})
        return httpx.Response(200, json={"days": [{"day": "2026-12-20", "charged": 250_000, "jobs": 42}]})

    with patch("ci_esta.ci_observability.providers.jog_cli.JogApiClient", side_effect=lambda token, **kw: JogApiClient(token, transport=httpx.MockTransport(handler))):
        assert jog_cli_main(["advice", "--repository", "acme/app"]) == 0
        out_advice = capsys.readouterr().out
        assert "jog-4vcpu" in out_advice and "jog_pat_header_token" not in out_advice
        assert jog_cli_main(["balance", "--org", "acme", "--days", "1"]) == 0
        out_balance = capsys.readouterr().out
        assert "$49.90" in out_balance and "3,800 / 5,000" in out_balance and "jog_pat_header_token" not in out_balance


def test_estimate_job_cost_matches_jog_and_github_rates() -> None:
    assert estimate_job_cost(["jog"], 60.0, runner_name="jog-1") == Decimal("0.001200")
    assert estimate_job_cost(["jog-max-16vcpu"], 30.0, runner_name="jog-2") == Decimal("0.008800")
    assert estimate_job_cost(["ubuntu-24.04"], 61.0, repository_private=True) == Decimal("0.012")
    assert estimate_job_cost(["ubuntu-24.04"], 61.0, repository_private=False) == Decimal("0")
    assert len(JOG_RATES) == 12


@pytest.mark.parametrize("bad", [{"cost": None}, {"cost": -1}, {"cost": 0.5}, {"seconds": None}, {"size": "unknown"}])
def test_incomplete_billing_evidence_cannot_replace_estimates(bad):
    with pytest.raises(ValueError):
        parse_job_run_telemetry({"size": "jog", "seconds": 60, "cost": 1200, **bad})


def test_real_zero_charge_is_valid():
    telemetry = parse_job_run_telemetry({"size": "jog", "seconds": 0, "cost": 0})
    assert telemetry.billed_cost_usd == 0


def test_partial_queue_cost_is_not_a_total():
    from ci_esta.lean.queue_report import cost_summary

    assert cost_summary([None, 0.002])["total_usd"] is None
    assert cost_summary([0, 0.002])["total_usd"] == 0.002


def test_offline_render_uses_the_recorded_rate(monkeypatch):
    report = _jog_report(["jog-8vcpu"])
    monkeypatch.setitem(JOG_RATES, "jog-8vcpu", (8, Decimal("0.50")))
    row = next(line for line in render_markdown(report).splitlines() if "jog-abc123" in line and "61s |" in line)
    assert "$0.004474" in row


def test_partial_io_observations_are_not_total_wait():
    samples = [{"startMs": 1000, "endMs": 2000, "ioStallUsec": 1000},
               {"startMs": 2000, "endMs": 3000, "ioStallUsec": None}]
    data = parse_job_run_telemetry({"size": "jog", "seconds": 2, "cost": 40, "resources": {"samples": samples}})
    assert data.io_stall_seconds is None


def test_parse_telemetry_clips_windows_deoverlaps_and_preserves_step_peaks() -> None:
    """INVARIANTS I2/I3: Units convert cleanly, overlaps never double-count, and window clipping holds."""
    start = datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC)
    end = start + timedelta(seconds=10)
    t0 = int(start.timestamp() * 1000)
    payload = {
        "size": "jog-8vcpu",
        "seconds": 10,
        "cost": 734,
        "cpuPeakMillicpus": 7901,
        "resources": {
            "samples": [
                # Out of window before job start (excluded)
                {"startMs": t0 - 3000, "endMs": t0 - 1000, "stepNumber": 1, "cpuMillicpus": 6000, "ioStallUsec": 900_000},
                # Straddles start: only [t0, t0+2s] overlaps (fraction 0.5)
                {"startMs": t0 - 2000, "endMs": t0 + 2000, "stepNumber": 2, "cpuMillicpus": 7887, "memoryExcludingCacheBytes": 2_000_000_000, "ioStallUsec": 400_000},
                # Out of order & overlapping [t0+1s, t0+4s]: only [t0+2s, t0+4s] counts (2s)
                {"startMs": t0 + 1000, "endMs": t0 + 4000, "stepNumber": 2, "cpuMillicpus": 3000, "memoryExcludingCacheBytes": 1_500_000_000, "ioStallUsec": 600_000},
                # Exact duplicate nested inside previous interval (ignored)
                {"startMs": t0 + 2000, "endMs": t0 + 3000, "stepNumber": 2, "cpuMillicpus": 8000, "ioStallUsec": 1_000_000},
                # Unassigned step boundary interval [t0+5s, t0+7s] (gap at 4..5s stays uncovered)
                {"startMs": t0 + 5000, "endMs": t0 + 7000, "stepNumber": None, "cpuMillicpus": 1000, "ioStallUsec": 100_000},
                # Straddles end: only [t0+8s, t0+10s] counts (2s)
                {"startMs": t0 + 8000, "endMs": t0 + 12000, "stepNumber": 3, "cpuMillicpus": 4000, "ioStallUsec": 200_000},
                # Non-finite / reversed samples (ignored without crashing)
                {"startMs": t0 + 5000, "endMs": t0 + 5000, "stepNumber": 3, "cpuMillicpus": 2000},
                {"startMs": float("nan"), "endMs": t0 + 9000, "stepNumber": 3, "cpuMillicpus": 2000},
            ],
            # Pre-aggregated steps include out-of-window time and must be replaced by clipped samples.
            "steps": [
                {"number": 2, "measuredMs": 99_000, "cpuMillicpus": 500},
            ],
        },
    }
    telemetry = parse_job_run_telemetry(
        payload,
        step_names={2: "Restore dependencies", 3: "Run tests"},
        window_start=start,
        window_end=end,
    )
    # Effective non-overlapping intervals: [0,2] @ 7.887c, [2,4] @ 3.0c, [5,7] @ 1.0c, [8,10] @ 4.0c -> 8.0s total.
    assert telemetry.covered_seconds == pytest.approx(8.0)
    assert telemetry.covered_seconds <= 10.0
    assert telemetry.used_core_seconds == pytest.approx(2 * 7.887 + 2 * 3.0 + 2 * 1.0 + 2 * 4.0)
    assert telemetry.peak_cores == pytest.approx(7.901)
    samples = telemetry.resource_samples()
    assert len(samples) == 4
    assert all(samples[i].end_seconds <= samples[i + 1].start_seconds for i in range(len(samples) - 1))
    assert samples[0].step_name == "Restore dependencies"
    assert samples[2].step_number is None and samples[2].step_name is None
    steps_by_num = {step.step_number: step for step in telemetry.step_resources()}
    assert set(steps_by_num) == {2, 3}
    assert steps_by_num[2].measured_seconds == pytest.approx(4.0)
    assert steps_by_num[2].peak_cores == pytest.approx(7.887)
    assert steps_by_num[2].avg_cores == pytest.approx((2 * 7.887 + 2 * 3.0) / 4.0, abs=1e-3)
    assert steps_by_num[3].measured_seconds == pytest.approx(2.0)
    assert steps_by_num[3].peak_cores == pytest.approx(4.0)


@pytest.mark.parametrize(
    ("bad_start", "bad_end", "bad_cores"),
    [
        (10.0, 10.0, 1.0),
        (10.0, 9.0, 1.0),
        (float("nan"), 10.0, 1.0),
        (0.0, float("inf"), 1.0),
        (0.0, 10.0, -0.1),
    ],
)
def test_resource_sample_rejects_invalid_windows_and_nonfinite_values(
    bad_start: float, bad_end: float, bad_cores: float
) -> None:
    """INVARIANT I2: Generic ResourceSample enforces finite nonnegative values and end > start."""
    with pytest.raises(ValueError):
        ResourceSample(start_seconds=bad_start, end_seconds=bad_end, avg_cores=bad_cores)


def test_jog_collect_two_stage_bounds_network_prioritizes_large_jobs_and_avoids_404_storms(monkeypatch) -> None:
    """INVARIANT I6: 1 repo list call + at most JOG_MAX_DETAIL_REQUESTS prioritized by reserved core-s."""
    monkeypatch.setenv("INPUT_JOG_TOKEN", "jog_pat_secret")
    start = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    end_long = start + timedelta(seconds=100)
    end_short = start + timedelta(seconds=20)
    start_ms = int(start.timestamp() * 1000)

    # 30 Jog jobs (exceeds JOG_MAX_DETAIL_REQUESTS=24): 4 large 8-vCPU jobs, 24 small 2-vCPU jobs, 2 unsettled jobs,
    # plus 1 duplicate job_id entry to verify deduplication.
    jobs = []
    list_rows = []
    for i in range(4):
        jid = 1000 + i
        jobs.append(
            _observe_job(
                GitHubJobV1(
                    id=jid,
                    name=f"big-{i}",
                    labels=["jog-8vcpu"],
                    runner_name=f"jog-b{i}",
                    status="completed",
                    conclusion="success",
                    started_at=start,
                    completed_at=end_long,
                    steps=[GitHubStepV1(number=1, name="Setup", status="completed", started_at=start, completed_at=end_long)],
                ),
                start,
                end_long,
            )
        )
        list_rows.append(
            {
                "jobId": jid,
                "job": {"repo": "acme/app", "name": f"big-{i}"},
                "at": end_long.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "size": "jog-8vcpu",
                "seconds": 100,
                "cost": 7334,
                "cpuPeakMillicpus": 7800,
                "resources": None,
            }
        )
    for i in range(24):
        jid = 2000 + i
        jobs.append(
            _observe_job(
                GitHubJobV1(
                    id=jid,
                    name=f"small-{i}",
                    labels=["jog"],
                    runner_name=f"jog-s{i}",
                    status="completed",
                    conclusion="success",
                    started_at=start,
                    completed_at=end_short,
                ),
                start,
                end_short,
            )
        )
        list_rows.append(
            {
                "jobId": jid,
                "job": {"repo": "acme/app", "name": f"small-{i}"},
                "at": end_short.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "size": "jog",
                "seconds": 20,
                "cost": 400,
                "cpuPeakMillicpus": 1200,
                "resources": None,
            }
        )
    # 2 jobs absent from Jog's complete list page (must NOT trigger doomed ?jobId= 404 requests).
    for i in range(2):
        jobs.append(
            _observe_job(
                GitHubJobV1(
                    id=3000 + i,
                    name=f"unsettled-{i}",
                    labels=["jog"],
                    runner_name=f"jog-u{i}",
                    status="completed",
                    conclusion="success",
                    started_at=start,
                    completed_at=end_short,
                ),
                start,
                end_short,
            )
        )
    # Duplicate job_id entry must be deduplicated.
    jobs.append(jobs[0])

    list_calls = 0
    detail_ids: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal list_calls
        if request.url.path.endswith("/advice/runs"):
            if "repo" in request.url.params:
                list_calls += 1
                # Simulate clock-skew 400 on first anchored `until` call to verify single fallback.
                if "until" in request.url.params:
                    return httpx.Response(400, json={"error": "bad_request"})
                return httpx.Response(200, json={"runs": list_rows, "next": None})
            jid = int(request.url.params["jobId"])
            detail_ids.append(jid)
            base = next(row for row in list_rows if row["jobId"] == jid)
            return httpx.Response(
                200,
                json={
                    "runs": [
                        {
                            **base,
                            "resources": {
                                "samples": [
                                    {"startMs": start_ms, "endMs": start_ms + 15_000, "stepNumber": 1, "cpuMillicpus": 7900}
                                ],
                                "steps": [{"number": 1, "measuredMs": 15_000, "cpuMillicpus": 7900}],
                            },
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"jobs": []})

    with patch.object(jog_api_module, "JogApiClient", side_effect=_mock_jog_client(handler)):
        evidence = JogEvidence.collect("acme/app", None, jobs)

    assert evidence is not None
    # 1 anchored list (400) + 1 unanchored list fallback.
    assert list_calls == 2
    # Hard cap on detail fetches; unsettled jobs (3000, 3001) never fetched; duplicate never double-fetched.
    assert len(detail_ids) == JOG_MAX_DETAIL_REQUESTS
    assert len(set(detail_ids)) == JOG_MAX_DETAIL_REQUESTS
    assert 3000 not in detail_ids and 3001 not in detail_ids
    # All 4 high-reservation 8-vCPU jobs are prioritized and get native samples.
    for big_id in range(1000, 1004):
        assert big_id in detail_ids
        assert len(evidence.job_samples(big_id)) == 1
        assert evidence.job_step_resources(big_id)[0].peak_cores == pytest.approx(7.9)
    # Remaining 4 matched small jobs outside the detail cap STILL keep Stage 1 billing and peak CPU.
    assert len(evidence.jobs) == 28
    uncapped_small = [jid for jid in range(2000, 2024) if jid not in detail_ids]
    assert len(uncapped_small) == 4
    for small_id in uncapped_small:
        assert evidence.jobs[small_id].billed_cost_usd == Decimal("0.000400")
        assert evidence.jobs[small_id].peak_cores == pytest.approx(1.2)
        assert evidence.job_samples(small_id) == ()


@pytest.mark.parametrize("status_code", [401, 403, 404, 409, 429, 503])
def test_jog_collect_aborts_immediately_on_list_failure_without_per_job_storm(monkeypatch, status_code: int) -> None:
    """INVARIANT I6: Auth, 404, rate-limit, or 5xx on Stage 1 never fans out to per-job calls."""
    monkeypatch.setenv("INPUT_JOG_TOKEN", "jog_pat_secret")
    start = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    end = start + timedelta(seconds=30)
    jobs = [
        _observe_job(
            GitHubJobV1(
                id=500 + i,
                name=f"job-{i}",
                labels=["jog"],
                runner_name=f"jog-{i}",
                status="completed",
                conclusion="success",
                started_at=start,
                completed_at=end,
            ),
            start,
            end,
        )
        for i in range(12)
    ]
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(status_code, json={"error": "failed"})

    with patch.object(jog_api_module, "JogApiClient", side_effect=_mock_jog_client(handler)):
        assert JogEvidence.collect("acme/app", "ci.yml", jobs) is None

    assert len(seen_urls) == 1
    assert "jobId=" not in seen_urls[0]


def test_jog_collect_circuit_breaker_stops_mid_detail_storm_and_preserves_stage1(monkeypatch) -> None:
    """INVARIANT I6: Mid-Stage 2 429/503 trips the circuit breaker, skips advice, and retains Stage 1 data."""
    monkeypatch.setenv("INPUT_JOG_TOKEN", "jog_pat_secret")
    start = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    end = start + timedelta(seconds=30)
    jobs = [
        _observe_job(
            GitHubJobV1(
                id=600 + i,
                name=f"job-{i}",
                labels=["jog"],
                runner_name=f"jog-{i}",
                status="completed",
                conclusion="success",
                started_at=start,
                completed_at=end,
            ),
            start,
            end,
        )
        for i in range(15)
    ]
    list_rows = [
        {
            "jobId": 600 + i,
            "job": {"repo": "acme/app", "name": f"job-{i}"},
            "at": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "size": "jog",
            "seconds": 30,
            "cost": 600,
            "cpuPeakMillicpus": 1100,
            "resources": None,
        }
        for i in range(15)
    ]
    detail_calls = 0
    advice_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal detail_calls, advice_calls
        if request.url.path.endswith("/advice"):
            advice_calls += 1
            return httpx.Response(200, json={"jobs": []})
        if "repo" in request.url.params:
            return httpx.Response(200, json={"runs": list_rows, "next": None})
        detail_calls += 1
        return httpx.Response(503, json={"error": "overloaded"})

    with (
        patch.object(jog_api_module, "JOG_MAX_WORKERS", 1),
        patch.object(jog_api_module, "JogApiClient", side_effect=_mock_jog_client(handler)),
    ):
        evidence = JogEvidence.collect("acme/app", "ci.yml", jobs)

    assert evidence is not None
    assert detail_calls == JOG_MAX_CONSECUTIVE_ERRORS
    assert advice_calls == 0
    assert len(evidence.jobs) == 15
    assert evidence.jobs[600].billed_cost_usd == Decimal("0.000600")


def test_jog_collect_verifies_identity_attempts_and_rejects_mismatches(monkeypatch) -> None:
    """INVARIANT I4: Distinct rerun attempts keep separate telemetry; mismatched repo/name/size/at/duplicate are rejected."""
    monkeypatch.setenv("INPUT_JOG_TOKEN", "jog_pat_secret")
    start = datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC)
    end = start + timedelta(seconds=40)
    start_ms = int(start.timestamp() * 1000)

    def make_job(jid: int, name: str, attempt: int = 1, label: str = "jog-8vcpu"):
        return _observe_job(
            GitHubJobV1(
                id=jid,
                name=name,
                run_attempt=attempt,
                labels=[label],
                runner_name=f"jog-{jid}",
                status="completed",
                conclusion="success",
                started_at=start,
                completed_at=end,
            ),
            start,
            end,
        )

    attempt1 = make_job(101, "Tests", attempt=1)
    attempt2 = make_job(102, "Tests", attempt=2)
    wrong_repo = make_job(103, "WrongRepo")
    wrong_name = make_job(104, "ExpectedName")
    wrong_tier = make_job(105, "WrongTier", label="jog-8vcpu")
    stale_at = make_job(106, "StaleCharge")
    duplicate = make_job(107, "DuplicateId")

    def base_res(mc: int) -> dict[str, object]:
        return {"samples": [{"startMs": start_ms, "endMs": start_ms + 20_000, "cpuMillicpus": mc}]}
    rows = [
        {"jobId": 101, "job": {"repo": "Acme/App", "name": "Tests"}, "at": end.strftime("%Y-%m-%dT%H:%M:%SZ"), "size": "jog-8vcpu", "seconds": 40, "cost": 2934, "resources": base_res(2000)},
        {"jobId": 102, "job": {"repo": "acme/app", "name": "Tests"}, "at": end.strftime("%Y-%m-%dT%H:%M:%SZ"), "size": "jog-8vcpu", "seconds": 40, "cost": 2934, "resources": base_res(5000)},
        {"jobId": 103, "job": {"repo": "other/repo", "name": "WrongRepo"}, "at": end.strftime("%Y-%m-%dT%H:%M:%SZ"), "size": "jog-8vcpu", "seconds": 40, "cost": 2934, "resources": base_res(1000)},
        {"jobId": 104, "job": {"repo": "acme/app", "name": "DifferentName"}, "at": end.strftime("%Y-%m-%dT%H:%M:%SZ"), "size": "jog-8vcpu", "seconds": 40, "cost": 2934, "resources": base_res(1000)},
        {"jobId": 105, "job": {"repo": "acme/app", "name": "WrongTier"}, "at": end.strftime("%Y-%m-%dT%H:%M:%SZ"), "size": "jog-max-8vcpu", "seconds": 40, "cost": 5867, "resources": base_res(1000)},
        {"jobId": 106, "job": {"repo": "acme/app", "name": "StaleCharge"}, "at": (start - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ"), "size": "jog-8vcpu", "seconds": 40, "cost": 2934, "resources": base_res(1000)},
        {"jobId": 107, "job": {"repo": "acme/app", "name": "DuplicateId"}, "at": end.strftime("%Y-%m-%dT%H:%M:%SZ"), "size": "jog-8vcpu", "seconds": 40, "cost": 2934, "resources": base_res(1000)},
        {"jobId": 107, "job": {"repo": "acme/app", "name": "DuplicateId"}, "at": end.strftime("%Y-%m-%dT%H:%M:%SZ"), "size": "jog-8vcpu", "seconds": 40, "cost": 2934, "resources": base_res(3000)},
    ]

    with patch.object(
        jog_api_module,
        "JogApiClient",
        side_effect=_mock_jog_client(lambda req: httpx.Response(200, json={"runs": rows, "next": None})),
    ):
        evidence = JogEvidence.collect("acme/app", None, [attempt1, attempt2, wrong_repo, wrong_name, wrong_tier, stale_at, duplicate])

    assert evidence is not None
    assert set(evidence.jobs) == {101, 102}
    assert evidence.jobs[101].used_core_seconds == pytest.approx(40.0)
    assert evidence.jobs[102].used_core_seconds == pytest.approx(100.0)


def test_allocation_prefers_native_samples_avoids_double_counting_and_falls_back_when_empty() -> None:
    """INVARIANTS I3/I5: Native samples win without reading logs; empty/out-of-window samples fall back cleanly."""
    start = datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC)
    end = start + timedelta(seconds=50)
    epoch_ms = int(start.timestamp() * 1000)

    def jog_job(jid: int, name: str):
        return _observe_job(
            GitHubJobV1(
                id=jid,
                name=name,
                labels=["jog-8vcpu"],
                runner_name=f"jog-{jid}",
                status="completed",
                started_at=start,
                completed_at=end,
                steps=[
                    GitHubStepV1(number=1, name="Measure runner CPU", status="completed", started_at=start, completed_at=start + timedelta(seconds=2)),
                    GitHubStepV1(number=2, name="Post Measure runner CPU", status="completed", started_at=end - timedelta(seconds=1), completed_at=end),
                ],
            ),
            start,
            end,
        )

    covered_job = jog_job(1, "covered-by-jog")
    empty_samples_job = jog_job(2, "empty-samples")
    out_of_window_job = jog_job(3, "wrong-window")
    hosted_job = _observe_job(
        GitHubJobV1(
            id=4,
            name="hosted-ubuntu",
            labels=["ubuntu-24.04"],
            runner_name="GitHub Actions 1",
            runner_group_name="GitHub Actions",
            status="completed",
            started_at=start,
            completed_at=end,
            steps=[
                GitHubStepV1(number=1, name="Measure runner CPU", status="completed", started_at=start, completed_at=start + timedelta(seconds=2)),
                GitHubStepV1(number=2, name="Post Measure runner CPU", status="completed", started_at=end - timedelta(seconds=1), completed_at=end),
            ],
        ),
        start,
        end,
    )

    ev = {
        1: parse_job_run_telemetry(
            {
                "size": "jog-8vcpu",
                "seconds": 50,
                "cost": 3667,
                "cpuPeakMillicpus": 7901,
                "resources": {
                    "samples": [
                        {"startMs": epoch_ms, "endMs": epoch_ms + 20_000, "stepNumber": 1, "cpuMillicpus": 4000},
                        {"startMs": epoch_ms + 20_000, "endMs": epoch_ms + 45_000, "stepNumber": 2, "cpuMillicpus": 2000},
                    ]
                },
            },
            window_start=start,
            window_end=end,
            job_id=1,
            run_attempt=1,
        ),
        2: parse_job_run_telemetry(
            {"size": "jog-8vcpu", "seconds": 50, "cost": 3667, "cpuPeakMillicpus": 656, "resources": {"samples": [], "steps": []}},
            window_start=start,
            window_end=end,
            job_id=2,
            run_attempt=1,
        ),
        # Exercises the real windowed JogEvidence.collect path where all samples fall outside [start, end].
        3: parse_job_run_telemetry(
            {
                "size": "jog-8vcpu",
                "seconds": 50,
                "cost": 3667,
                "cpuPeakMillicpus": 7700,
                "resources": {"samples": [{"startMs": 0, "endMs": 30_000, "cpuMillicpus": 5000}]},
            },
            window_start=start,
            window_end=end,
            job_id=3,
            run_attempt=1,
        ),
    }
    assert ev[3].peak_cores is None and ev[3].samples == []
    log = f"2026-12-20T10:00:49Z [ci-esta-job-cpu] start_ms={epoch_ms + 500} end_ms={epoch_ms + 49000} used_usec=90000000"
    read_log = Mock(return_value=log)
    rows = allocation.collect(
        [covered_job, empty_samples_job, out_of_window_job, hosted_job],
        [],
        None,
        "",
        repository_private=True,
        pricing_plugins=("auto",),
        evidence=ev,
        read_job_log=read_log,
    )
    by_id = {row.job_id: row.cpu_allocation for row in rows}
    # Job 1 used Jog native samples (45s, 130 core-s, 7.901 peak) and did NOT read logs (no double counting).
    assert by_id[1].covered_seconds == pytest.approx(45.0)
    assert by_id[1].used_core_seconds == pytest.approx(130.0)
    assert by_id[1].peak_sampled_cores == pytest.approx(7.901)
    # Job 2 had empty Jog samples: fell back to log counter for totals while preserving Jog's 0.656 peak.
    assert by_id[2].covered_seconds == pytest.approx(48.5)
    assert by_id[2].used_core_seconds == pytest.approx(90.0)
    assert by_id[2].peak_sampled_cores == pytest.approx(0.656)
    # Job 3 had out-of-window samples: fell back to log counter without polluting peak from wrong-window data.
    assert by_id[3].covered_seconds == pytest.approx(48.5)
    assert by_id[3].used_core_seconds == pytest.approx(90.0)
    assert by_id[3].peak_sampled_cores is None
    # Job 4 is non-Jog hosted Ubuntu: measured normally via hosted log fallback.
    assert by_id[4].cores == 2
    assert by_id[4].used_core_seconds == pytest.approx(90.0)
    # Log was read for jobs 2, 3, and 4 — never for job 1.
    assert {call.args[0] for call in read_log.call_args_list} == {2, 3, 4}


def test_legacy_saved_jog_report_without_samples_or_step_peaks_replays_offline() -> None:
    """INVARIANT I7: Reports saved before native samples/step peaks remain readable offline."""
    report = _jog_report(["jog-8vcpu"])
    legacy_payload = {
        "jobs": {
            "9001": {
                "billed_cost_usd": "0.004400",
                "covered_seconds": 55.0,
                "used_core_seconds": 165.0,
                "peak_cores": 5.2,
                "size": "jog-8vcpu",
                "billed_seconds": 60.0,
                "steps": [
                    {"step_number": 1, "step_name": "Build", "measured_seconds": 55.0, "avg_cores": 3.0},
                ],
            }
        },
        "advice": [],
    }
    saved = report.model_copy(update={"extensions": {**report.extensions, EXTENSION: {"jog": legacy_payload}}})
    replayed = CiObservabilityReportV1.model_validate_json(saved.model_dump_json())
    assert len(read_evidence(replayed)) == 1
    assert read_job_evidence(replayed)[9001].billed_cost_usd == Decimal("0.004400")
    assert read_job_evidence(replayed)[9001].provider is None
    assert read_job_samples(replayed, 9001) == ()
    steps = read_job_step_resources(replayed, 9001)
    assert len(steps) == 1 and isinstance(steps[0], StepResourceEvidence) and steps[0].peak_cores is None
    assert "Jog runner telemetry" in render_markdown(replayed)


def test_step_number_alignment_rejects_unknown_skipped_and_time_misaligned_steps() -> None:
    """INVARIANT (Step alignment): Unaligned step numbers clear step attribution without dropping job CPU."""
    start = datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC)
    end = start + timedelta(seconds=30)
    t0 = int(start.timestamp() * 1000)
    job = _observe_job(
        GitHubJobV1(
            id=801,
            name="Tests",
            run_attempt=2,
            source_run_id=9999,
            labels=["jog-8vcpu"],
            runner_name="jog-801",
            status="completed",
            conclusion="success",
            started_at=start,
            completed_at=end,
            steps=[
                GitHubStepV1(number=1, name="Setup", status="completed", conclusion="success", started_at=start, completed_at=start + timedelta(seconds=10)),
                GitHubStepV1(number=2, name="Skipped step", status="completed", conclusion="skipped", started_at=start + timedelta(seconds=10), completed_at=start + timedelta(seconds=10)),
                GitHubStepV1(number=3, name="Run suite", status="completed", conclusion="success", started_at=start + timedelta(seconds=10), completed_at=end),
            ],
        ),
        start,
        end,
    )
    payload = {
        "size": "jog-8vcpu",
        "seconds": 30,
        "cost": 2200,
        "resources": {
            "samples": [
                # Aligned with step 1 (0..10s)
                {"startMs": t0 + 1000, "endMs": t0 + 5000, "stepNumber": 1, "cpuMillicpus": 6000},
                # Misaligned: points to skipped step 2
                {"startMs": t0 + 10_000, "endMs": t0 + 12_000, "stepNumber": 2, "cpuMillicpus": 2000},
                # Misaligned: step 99 does not exist in job.steps
                {"startMs": t0 + 12_000, "endMs": t0 + 15_000, "stepNumber": 99, "cpuMillicpus": 3000},
                # Misaligned: claims step 1 (0..10s) but occurs at 20..25s
                {"startMs": t0 + 20_000, "endMs": t0 + 25_000, "stepNumber": 1, "cpuMillicpus": 5000},
                # Aligned with step 3 (10..30s)
                {"startMs": t0 + 25_000, "endMs": t0 + 29_000, "stepNumber": 3, "cpuMillicpus": 4000},
            ],
            "steps": [
                {"number": 1, "measuredMs": 9000, "cpuMillicpus": 5500},
                {"number": 2, "measuredMs": 2000, "cpuMillicpus": 2000},
                {"number": 99, "measuredMs": 3000, "cpuMillicpus": 3000},
                {"number": 3, "measuredMs": 4000, "cpuMillicpus": 4000},
            ],
        },
    }
    # A sample that only grazes the end of setup cannot all belong to setup.
    crossing = {"startMs": t0 + 9000, "endMs": t0 + 19_000, "stepNumber": 1, "cpuMillicpus": 8000}
    crossed = parse_job_run_telemetry(
        {**payload, "resources": {"samples": [payload["resources"]["samples"][0], crossing]}},
        observed_steps=job.steps,
    )
    assert crossed.samples[1].step_number is None
    assert crossed.peak_cores == 8.0
    assert crossed.steps[0].peak_cores == 6.0

    # A known empty job step list differs from an offline parse without GitHub context.
    empty = parse_job_run_telemetry(payload, observed_steps=[])
    assert empty.steps == []
    assert empty.covered_seconds == pytest.approx(18.0)
    assert all(sample.step_number is None for sample in empty.samples)
    telemetry = parse_job_run_telemetry(
        payload,
        observed_steps=job.steps,
        window_start=job.started_at,
        window_end=job.completed_at,
        job_id=job.job_id,
        run_attempt=job.run_attempt,
        source_run_id=job.source_run_id,
    )
    # Job-level provenance and CPU coverage are preserved across all 5 in-window intervals (18s total).
    assert (telemetry.provider, telemetry.job_id, telemetry.run_attempt, telemetry.source_run_id) == ("jog", 801, 2, 9999)
    assert telemetry.covered_seconds == pytest.approx(18.0)
    assert [s.step_number for s in telemetry.resource_samples()] == [1, None, None, None, 3]
    assert [s.step_name for s in telemetry.resource_samples()] == ["Setup", None, None, None, "Run suite"]
    # Step summaries include ONLY aligned steps 1 and 3 (never skipped step 2, nonexistent step 99, or 20..25s sample).
    steps_by_num = {s.step_number: s for s in telemetry.step_resources()}
    assert set(steps_by_num) == {1, 3}
    assert steps_by_num[1].measured_seconds == pytest.approx(4.0)
    assert steps_by_num[1].peak_cores == pytest.approx(6.0)
    assert steps_by_num[3].measured_seconds == pytest.approx(4.0)
    assert steps_by_num[3].peak_cores == pytest.approx(4.0)


def test_jog_collect_ignores_non_jog_and_empty_label_jobs_even_when_list_is_truncated(monkeypatch) -> None:
    """INVARIANT (I4/I6): Truncated Stage 1 pagination never crashes on empty labels or fetches non-Jog jobs."""
    monkeypatch.setenv("INPUT_JOG_TOKEN", "jog_pat_secret")
    start = datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC)
    end = start + timedelta(seconds=30)
    empty_label_job = _observe_job(
        GitHubJobV1(id=901, name="NoLabel", labels=[], runner_name=None, status="completed", started_at=start, completed_at=end),
        start,
        end,
    )
    ubuntu_job = _observe_job(
        GitHubJobV1(id=902, name="Hosted", labels=["ubuntu-latest"], runner_name="GitHub Actions 1", status="completed", started_at=start, completed_at=end),
        start,
        end,
    )
    jog_job = _observe_job(
        GitHubJobV1(id=903, name="JogJob", labels=["jog-4vcpu"], runner_name="jog-903", status="completed", started_at=start, completed_at=end),
        start,
        end,
    )
    detail_ids: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if "repo" in request.url.params:
            return httpx.Response(200, json={"runs": [], "next": "cursor-page-2"})
        jid = int(request.url.params["jobId"])
        detail_ids.append(jid)
        return httpx.Response(
            200,
            json={
                "runs": [
                    {
                        "jobId": jid,
                        "job": {"repo": "acme/app", "name": "JogJob"},
                        "at": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
                        "size": "jog-4vcpu",
                        "seconds": 30,
                        "cost": 1200,
                        "resources": {"samples": [], "steps": []},
                    }
                ]
            },
        )

    with patch.object(jog_api_module, "JogApiClient", side_effect=_mock_jog_client(handler)):
        evidence = JogEvidence.collect("acme/app", None, [empty_label_job, ubuntu_job, jog_job])

    assert evidence is not None
    assert evidence.provider == "jog"
    assert detail_ids == [903]
    assert set(evidence.jobs) == {903}
    assert (evidence.jobs[903].provider, evidence.jobs[903].job_id, evidence.jobs[903].run_attempt) == ("jog", 903, 1)
