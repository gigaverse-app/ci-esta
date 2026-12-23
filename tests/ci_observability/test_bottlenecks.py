"""Provider-neutral per-phase CPU, duration, overlap and evidence attribution tests."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pytest

from ci_esta.ci_observability import allocation
from ci_esta.ci_observability.action import ActionConfig, run
from ci_esta.ci_observability.bottlenecks import (
    BottleneckKind,
    ClassificationBasis,
    CpuScope,
    CpuSource,
    EvidenceConfidence,
    EvidenceStatus,
    RunDiagnosticsV1,
    ShardPoolMatchStatus,
    StepPhase,
    analyze_report,
    classify_step_phase,
)
from ci_esta.ci_observability.critical_path import CriticalPathResult, PathNode, analyze, hydrate_observed_nodes
from ci_esta.ci_observability.github import GitHubActionsClient
from ci_esta.ci_observability.models import (
    ActionsJobGateSelectorV1,
    CiObservabilityReportV1,
    GateKind,
    GitHubJobV1,
    GitHubRunRepositoryV1,
    GitHubRunV1,
    GitHubStepV1,
    RunnerSkuRateV1,
)
from ci_esta.ci_observability.providers import EXTENSION
from ci_esta.ci_observability.providers.jog_api import JogEvidence, JogJobTelemetryV1, JogStepResourcesV1
from ci_esta.ci_observability.report import build_report, build_unavailable_report, render_markdown
from ci_esta.measurements import CacheOperationMeasurement, ShardInterval, ShardPoolMeasurement
from tests.ci_observability.run_history_fixtures import usual_run_time  # noqa: F401  (autouse)

HEAD_SHA = "a" * 40
ORIGIN = datetime(2026, 12, 21, 12, 0, 0, tzinfo=UTC)
BENCHMARK_ROOT = Path("docs/benchmarks")


def _at(seconds: float) -> datetime:
    return ORIGIN + timedelta(seconds=seconds)


def _step(
    number: int,
    name: str,
    start: float | None,
    end: float | None,
    *,
    status: str = "completed",
    conclusion: str | None = "success",
) -> GitHubStepV1:
    return GitHubStepV1(
        number=number,
        name=name,
        status=status,
        conclusion=conclusion,
        started_at=_at(start) if start is not None else None,
        completed_at=_at(end) if end is not None else None,
    )


def _job(
    job_id: int,
    name: str,
    start: float | None,
    end: float | None,
    *,
    created: float | None = None,
    steps: list[GitHubStepV1] | None = None,
    labels: list[str] | None = None,
    runner_name: str | None = "worker-1",
    status: str = "completed",
    conclusion: str | None = "success",
    attempt: int = 1,
    source_run_id: int | None = None,
    parent_run_attempt: int | None = None,
) -> GitHubJobV1:
    return GitHubJobV1(
        id=job_id,
        name=name,
        run_attempt=attempt,
        source_run_id=source_run_id,
        parent_run_attempt=parent_run_attempt,
        status=status,
        conclusion=conclusion,
        created_at=_at(created) if created is not None else None,
        started_at=_at(start) if start is not None else None,
        completed_at=_at(end) if end is not None else None,
        labels=labels or ["pool-8vcpu"],
        runner_name=runner_name,
        steps=steps or [],
    )


def _run(run_id: int = 500, attempt: int = 1, created: float = 0.0, started: float = 0.0) -> GitHubRunV1:
    return GitHubRunV1(
        id=run_id,
        name="CI",
        run_attempt=attempt,
        status="completed",
        conclusion="success",
        created_at=_at(created),
        run_started_at=_at(started),
        head_sha=HEAD_SHA,
    )


def test_case1_76s_job_distinguishes_setup_peak_work_cpu_and_shard_occupancy(monkeypatch: pytest.MonkeyPatch) -> None:
    """INVARIANT: 76s job with 3 shards (97% occupancy), 31s work avg 3.2/8, setup peak 7.9/8
    separates setup peak from work CPU, separates slot occupancy from CPU utilization, and
    keeps sticky markdown rendering untouched."""
    job = _job(
        101,
        "Tests",
        0,
        76,
        created=0,
        runner_name="pod-tests-1",
        labels=["pool-8vcpu"],
        steps=[
            _step(1, "Set up job", 0, 1),
            _step(2, "Run actions/checkout@v7", 1, 3),
            _step(3, "Run ./actions/setup-cached-uv", 3, 38),
            _step(4, "Run pytest shards", 38, 69),
            _step(5, "Post Run actions/checkout@v7", 69, 73),
            _step(6, "Complete job", 73, 74),
        ],
    )
    gate = _job(102, "Validation gate", 77, 79, created=76, steps=[_step(1, "Validate gate", 77, 79)])
    base_report = build_report(
        repository="example/project",
        pull_request_number=1,
        run=_run(),
        latest_jobs=[job, gate],
        billing_jobs=[job, gate],
        commit_statuses=[],
        gate_selectors=[ActionsJobGateSelectorV1(kind=GateKind.ACTIONS_JOB, job_name="Validation gate")],
        observed_at=_at(80),
        job_dependencies={"Tests": [], "Validation gate": ["Tests"]},
    )
    # Prometheus cAdvisor counter:
    # - [0..3]: 3s @ 1.0 core = 3.0 core-s
    # - [3..13]: 10s @ 7.9 cores = 79.0 core-s (setup peak inside setup-cached-uv)
    # - [13..38]: 25s @ 3.84 cores = 96.0 core-s (rest of setup-cached-uv)
    # - [38..69]: 31s @ 3.2 cores = 99.2 core-s (31s pytest window avg 3.2 of 8)
    # - [69..76]: 7s @ 0.5 cores = 3.5 core-s (teardown + post-step gap)
    t0 = ORIGIN.timestamp()
    samples = [
        [t0 + 0, "0.0"],
        [t0 + 3, "3.0"],
        [t0 + 13, "82.0"],
        [t0 + 38, "178.0"],
        [t0 + 69, "277.2"],
        [t0 + 76, "280.7"],
    ]
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            json={"data": {"result": [{"values": samples}] if "pod-tests-1" in str(request.url) else []}},
        )
    )
    client = httpx.Client(transport=transport)
    monkeypatch.setattr(allocation.httpx, "Client", lambda **options: client)
    rate = RunnerSkuRateV1(sku="linux_8_core", runner_label="pool-8vcpu", allocated_cores=8)
    allocated = allocation.collect(base_report.billing_jobs, [rate], "http://prometheus", "arc-runners")

    # 3 shards across 31s wall -> active = 31 + 30 + 29.21 = 90.21s -> 97.0% slot occupancy.
    shard_pool = ShardPoolMeasurement(
        run_id=500,
        run_attempt=1,
        head_sha=HEAD_SHA,
        pool="Tests:1-3",
        configured_shards=3,
        cpu_count=8,
        shards=[
            ShardInterval(index=1, start_seconds=0.0, end_seconds=31.0, exit_code=0),
            ShardInterval(index=2, start_seconds=0.0, end_seconds=30.0, exit_code=0),
            ShardInterval(index=3, start_seconds=0.0, end_seconds=29.21, exit_code=0),
        ],
    )
    enriched = base_report.model_copy(
        update={
            "billing_jobs": allocated,
            "latest_attempt_jobs": allocated,
            "measurements": [shard_pool],
        }
    )
    sticky_before = render_markdown(enriched)
    diag = analyze_report(enriched)
    tests_diag = next(item for item in diag.jobs if item.name == "Tests")
    phases = {phase.phase: phase for phase in tests_diag.phases}

    # Authoritative lifecycle/known-action setup (38s) + teardown (5s) + post-step gap (2s) vs 31s work.
    assert tests_diag.step_timing_status == EvidenceStatus.COMPLETE
    assert phases[StepPhase.SETUP].wall_seconds == pytest.approx(38.0)
    assert phases[StepPhase.SETUP].authoritative_wall_seconds == pytest.approx(38.0)
    assert phases[StepPhase.SETUP].hinted_wall_seconds == pytest.approx(0.0)
    assert phases[StepPhase.WORK].wall_seconds == pytest.approx(31.0)
    assert phases[StepPhase.WORK].hinted_wall_seconds == pytest.approx(31.0)
    assert phases[StepPhase.TEARDOWN].wall_seconds == pytest.approx(5.0)
    assert phases[StepPhase.TEARDOWN].authoritative_wall_seconds == pytest.approx(5.0)
    assert tests_diag.unaccounted_gap_seconds == pytest.approx(2.0)
    assert tests_diag.post_last_step_gap_seconds == pytest.approx(2.0)
    assert tests_diag.authoritative_non_work_seconds == pytest.approx(43.0)

    # Measured CPU and explicit peak scope: 7.9 peak in setup vs 3.2 avg in 31s pytest step.
    assert tests_diag.cpu.status == EvidenceStatus.COMPLETE
    assert tests_diag.cpu.allocated_cores == 8.0
    assert tests_diag.cpu.peak_sampled_cores == pytest.approx(7.9)
    assert tests_diag.cpu.peak_scope == CpuScope.JOB
    assert tests_diag.cpu.peak_phase == StepPhase.SETUP
    assert tests_diag.cpu.peak_phase_confidence == EvidenceConfidence.AUTHORITATIVE
    assert tests_diag.cpu.peak_step_name == "Run ./actions/setup-cached-uv"
    assert tests_diag.cpu.peak_source == CpuSource.PROMETHEUS
    assert phases[StepPhase.SETUP].peak_sampled_cores == pytest.approx(7.9)
    assert phases[StepPhase.WORK].average_cores == pytest.approx(3.2)
    assert phases[StepPhase.WORK].utilization_ratio == pytest.approx(0.4)
    assert phases[StepPhase.WORK].unused_core_seconds == pytest.approx(148.8)

    # Shard slot occupancy (97%) is explicitly separated from CPU utilization (40%).
    assert len(tests_diag.shard_pools) == 1
    pool_diag = tests_diag.shard_pools[0]
    assert pool_diag.match_status == ShardPoolMatchStatus.MATCHED
    assert pool_diag.slot_occupancy == pytest.approx(0.97, abs=1e-3)
    assert pool_diag.overlap_seconds == pytest.approx(59.21)
    assert pool_diag.slots_per_allocated_core == pytest.approx(0.375)

    # Evidence-backed findings surface all four issues without sizing prescriptions or name-only claims.
    finding_kinds = {f.kind for f in diag.findings if f.job_name == "Tests"}
    assert {
        BottleneckKind.NON_WORK_PHASE_OVERHEAD,
        BottleneckKind.PEAK_CPU_OUTSIDE_STEP,
        BottleneckKind.UNDERUTILIZED_MEASURED_CPU,
        BottleneckKind.OCCUPANCY_CPU_DIVERGENCE,
    }.issubset(finding_kinds)
    assert all(f.on_observed_critical_path is True for f in diag.findings if f.job_name == "Tests")

    # Sticky rendering is unchanged.
    assert render_markdown(enriched) == sticky_before


def test_case2_46s_job_waiting_on_38s_plan_handoff_separates_critical_path_slack_and_overlap() -> None:
    """INVARIANT: 46s job waiting on 38s plan handoff exposes upstream wait, handoff/queue split,
    zero observed slack on the critical chain, and positive slack on a longer parallel job."""
    plan = _job(
        201,
        "plan",
        0,
        38,
        created=0,
        steps=[
            _step(1, "Set up job", 0, 2),
            _step(2, "Plan pytest shards", 2, 36),
            _step(3, "Complete job", 36, 38),
        ],
    )
    work = _job(
        202,
        "tests",
        40,
        86,
        created=39,
        steps=[
            _step(1, "Set up job", 40, 42),
            _step(2, "Run pytest", 42, 84),
            _step(3, "Complete job", 84, 86),
        ],
    )
    parallel_lint = _job(
        203,
        "lint",
        1,
        55,
        created=0,
        steps=[
            _step(1, "Set up job", 1, 3),
            _step(2, "Run ruff check", 3, 53),
            _step(3, "Complete job", 53, 55),
        ],
    )
    gate = _job(204, "Validation gate", 87, 89, created=86, steps=[_step(1, "Check gate", 87, 89)])

    report = build_report(
        repository="example/project",
        pull_request_number=1,
        run=_run(),
        latest_jobs=[plan, work, parallel_lint, gate],
        billing_jobs=[plan, work, parallel_lint, gate],
        commit_statuses=[],
        gate_selectors=[ActionsJobGateSelectorV1(kind=GateKind.ACTIONS_JOB, job_name="Validation gate")],
        observed_at=_at(90),
        job_dependencies={
            "plan": [],
            "lint": [],
            "tests": ["plan"],
            "Validation gate": ["tests", "lint"],
        },
    )
    diag = analyze_report(report)
    assert diag.critical_path_status == EvidenceStatus.COMPLETE
    assert diag.observed_critical_path == ["plan", "tests", "Validation gate"]
    assert diag.execution_critical_path == ["plan", "tests", "Validation gate"]
    assert diag.observed_elapsed_seconds == pytest.approx(89.0)
    assert diag.execution_critical_path_seconds == pytest.approx(86.0)
    assert diag.critical_path_delay_seconds == pytest.approx(3.0)

    # Overlap accounting: sum = 38 + 46 + 54 + 2 = 140s, union = [0,86] U [87,89] = 88s, overlap = 52s.
    assert diag.summed_job_wall_seconds == pytest.approx(140.0)
    assert diag.active_union_wall_seconds == pytest.approx(88.0)
    assert diag.job_overlap_seconds == pytest.approx(52.0)
    assert diag.effective_concurrency == pytest.approx(140.0 / 88.0, abs=1e-3)

    by_name = {item.name: item for item in diag.jobs}
    tests_cp = by_name["tests"].critical_path
    assert tests_cp.on_observed_critical_path is True
    assert tests_cp.observed_slack_seconds == pytest.approx(0.0)
    assert tests_cp.execution_slack_seconds == pytest.approx(0.0)
    assert tests_cp.blocking_prerequisite == "plan"
    assert tests_cp.upstream_wait_seconds == pytest.approx(38.0)
    assert tests_cp.handoff_delay_seconds == pytest.approx(1.0)
    assert tests_cp.queue_seconds == pytest.approx(1.0)
    assert tests_cp.post_prerequisite_delay_seconds == pytest.approx(2.0)
    assert by_name["tests"].overlap_with_other_jobs_seconds == pytest.approx(15.0)

    # Plan step "Plan pytest shards" stays unknown rather than falsely claiming test execution.
    plan_step = next(s for s in by_name["plan"].steps if s.name == "Plan pytest shards")
    assert plan_step.phase == StepPhase.UNKNOWN
    assert plan_step.classification_basis == ClassificationBasis.UNCLASSIFIED
    assert by_name["plan"].critical_path.downstream_blocked_jobs == ["tests"]

    # lint ran longer than tests (54s > 46s) but has 31s of real observed slack.
    lint_cp = by_name["lint"].critical_path
    assert lint_cp.on_observed_critical_path is False
    assert lint_cp.observed_slack_seconds == pytest.approx(31.0)
    assert lint_cp.execution_slack_seconds == pytest.approx(30.0)
    assert by_name["lint"].overlap_with_other_jobs_seconds == pytest.approx(52.0)

    upstream = [f for f in diag.findings if f.kind == BottleneckKind.UPSTREAM_HANDOFF_WAIT]
    assert [f.job_name for f in upstream] == ["tests"]
    assert upstream[0].impact_seconds == pytest.approx(38.0)
    assert upstream[0].on_observed_critical_path is True
    assert upstream[0].observed_slack_seconds == pytest.approx(0.0)


def test_names_alone_never_authorize_bottlenecks_while_structured_evidence_does() -> None:
    """INVARIANT: Low-confidence name hints (even 'Install dependencies') NEVER authorize
    NON_WORK_PHASE_OVERHEAD; explicit structured evidence (CacheOperationMeasurement) does."""
    job = _job(
        301,
        "Tests",
        0,
        70,
        created=0,
        steps=[
            _step(1, "Set up job", 0, 1),
            _step(2, "Install dependencies", 1, 41),  # 40s free-form name hint only
            _step(3, "Custom work", 41, 69),
            _step(4, "Complete job", 69, 70),
        ],
    )
    report = build_report(
        repository="example/project",
        pull_request_number=None,
        run=_run(),
        latest_jobs=[job],
        billing_jobs=[job],
        commit_statuses=[],
        gate_selectors=[],
        observed_at=_at(75),
    )
    diag_hint_only = analyze_report(report)
    setup_hint = next(p for p in diag_hint_only.jobs[0].phases if p.phase == StepPhase.SETUP)
    assert setup_hint.wall_seconds == pytest.approx(41.0)
    assert setup_hint.authoritative_wall_seconds == pytest.approx(1.0)
    assert setup_hint.hinted_wall_seconds == pytest.approx(40.0)
    assert not any(f.kind == BottleneckKind.NON_WORK_PHASE_OVERHEAD for f in diag_hint_only.findings)

    # Adding authoritative CacheOperationMeasurement naming exact restore_step upgrades confidence.
    cache_op = CacheOperationMeasurement(
        run_id=500,
        run_attempt=1,
        head_sha=HEAD_SHA,
        job="Tests",
        scope="uv-env",
        cache_kind="download",
        outcome="exact-hit",
        restore_step="Install dependencies",
    )
    diag_structured = analyze_report(report.model_copy(update={"measurements": [cache_op]}))
    step2 = next(s for s in diag_structured.jobs[0].steps if s.number == 2)
    assert step2.phase == StepPhase.SETUP
    assert step2.classification_basis == ClassificationBasis.STRUCTURED_EVIDENCE
    assert step2.classification_confidence == EvidenceConfidence.AUTHORITATIVE
    assert any(f.kind == BottleneckKind.NON_WORK_PHASE_OVERHEAD for f in diag_structured.findings)


def test_observed_slack_differs_from_execution_slack_and_hydrates_legacy_reports() -> None:
    """INVARIANT: Observed slack holds downstream delays fixed; hydrating a legacy PathNode
    produces identical observed slack and handoff/queue splits."""
    cpu_job = _job(1, "cpu", 0, 20, created=0)
    delayed_job = _job(2, "delayed", 30, 31, created=5)
    gate = _job(3, "gate", 32, 33, created=31)
    result = analyze(ORIGIN, [cpu_job, delayed_job, gate], {"cpu": [], "delayed": [], "gate": ["cpu", "delayed"]}, ["gate"])
    assert result.status == "complete"
    nodes = {n.name: n for n in result.nodes}
    assert nodes["cpu"].slack_seconds == pytest.approx(0.0)
    assert nodes["cpu"].observed_slack_seconds == pytest.approx(11.0)
    assert nodes["delayed"].slack_seconds == pytest.approx(19.0)
    assert nodes["delayed"].observed_slack_seconds == pytest.approx(0.0)
    assert nodes["delayed"].handoff_delay_seconds == pytest.approx(5.0)
    assert nodes["delayed"].queue_seconds == pytest.approx(25.0)

    legacy = CriticalPathResult(
        status="complete",
        elapsed_seconds=result.elapsed_seconds,
        execution_seconds=result.execution_seconds,
        observed_path=result.observed_path,
        execution_path=result.execution_path,
        nodes=[
            PathNode(
                name=n.name,
                needs=n.needs,
                conclusion=n.conclusion,
                execution_seconds=n.execution_seconds,
                delay_seconds=n.delay_seconds,
                slack_seconds=n.slack_seconds,
            )
            for n in result.nodes
        ],
    )
    hydrated = {n.name: n for n in hydrate_observed_nodes(legacy, {"cpu": 0.0, "delayed": 5.0, "gate": 31.0})}
    for name in ("cpu", "delayed", "gate"):
        assert hydrated[name].observed_slack_seconds == nodes[name].observed_slack_seconds
        assert hydrated[name].handoff_delay_seconds == nodes[name].handoff_delay_seconds
        assert hydrated[name].queue_seconds == nodes[name].queue_seconds
        assert hydrated[name].blocking_prerequisite == nodes[name].blocking_prerequisite


def test_mixed_job_counter_and_resource_log_preserves_distinct_coverage_and_peak_scopes() -> None:
    """INVARIANT: Combining measure-runner-cpu (job scope) with ci-esta-resources (step scope)
    keeps coverage_scope=job while preserving peak_scope=step and the measured step peak."""
    job = _job(
        7,
        "build",
        0,
        100,
        created=0,
        labels=["configured"],
        steps=[
            _step(1, "Measure runner CPU", 1, 2),
            _step(2, "Run ./actions/setup-cached-uv", 2, 40),
            _step(3, "Run pytest", 40, 71),
            _step(4, "Post Measure runner CPU", 98, 99),
        ],
    )
    report = build_report(
        repository="example/project",
        pull_request_number=None,
        run=_run(),
        latest_jobs=[job],
        billing_jobs=[job],
        commit_statuses=[],
        gate_selectors=[],
        observed_at=_at(105),
    )
    epoch_ms = int(ORIGIN.timestamp() * 1000)
    log = "\n".join([
        f"{_at(98.5).isoformat().replace('+00:00', 'Z')} [ci-esta-job-cpu] start_ms={epoch_ms + 1500} end_ms={epoch_ms + 98500} used_usec=420000000",
        f"{_at(41).isoformat().replace('+00:00', 'Z')} [ci-test-resource] initial cpu.stat",
        f"{_at(41.001).isoformat().replace('+00:00', 'Z')} [ci-test-resource]   usage_usec 0",
        f"{_at(56).isoformat().replace('+00:00', 'Z')} [ci-test-resource] cpu.stat usage_usec 48000000",
        f"{_at(71).isoformat().replace('+00:00', 'Z')} [ci-test-resource] final cpu.stat",
        f"{_at(71.001).isoformat().replace('+00:00', 'Z')} [ci-test-resource]   usage_usec 96000000",
    ])
    rate = RunnerSkuRateV1(runner_label="configured", sku="linux_8_core", allocated_cores=8)
    (allocated,) = allocation.collect(
        report.billing_jobs,
        [rate],
        None,
        "",
        resource_steps={"Measure runner CPU", "Run pytest"},
        read_job_log=Mock(return_value=log),
    )
    assert allocated.cpu_allocation is not None
    assert allocated.cpu_allocation.coverage_scope == CpuScope.JOB
    assert allocated.cpu_allocation.source == CpuSource.MIXED
    assert allocated.cpu_allocation.peak_scope == CpuScope.STEP
    assert allocated.cpu_allocation.peak_step_name == "Run pytest"
    assert allocated.cpu_allocation.peak_source == CpuSource.RESOURCE_LOG

    diag = analyze_report(report.model_copy(update={"latest_attempt_jobs": [allocated], "billing_jobs": [allocated]}))
    job_diag = diag.jobs[0]
    phases = {p.phase: p for p in job_diag.phases}
    assert job_diag.cpu.coverage_scope == CpuScope.JOB
    assert job_diag.cpu.peak_scope == CpuScope.STEP
    assert job_diag.cpu.peak_step_name == "Run pytest"
    assert phases[StepPhase.WORK].average_cores == pytest.approx(3.2)
    assert phases[StepPhase.SETUP].cpu_status == EvidenceStatus.UNAVAILABLE
    assert phases[StepPhase.SETUP].average_cores is None


def test_offline_replay_uses_shared_step_resources_contract_and_enforces_exact_identity() -> None:
    """INVARIANT: Offline replay recovers StepResourceEvidence via JobEvidence.step_resources()
    only when run/attempt/job+step_number match, and rejects mismatched identity."""
    job = _job(
        9001,
        "Tests",
        0,
        76,
        created=0,
        labels=["jog-8vcpu"],
        runner_name="jog-vm-1",
        steps=[
            _step(1, "Set up job", 0, 1),
            _step(2, "Run ./actions/setup-cached-uv", 1, 36),
            _step(3, "Run pytest", 36, 67),
            _step(4, "Complete job", 67, 76),
        ],
    )
    jog_telemetry = JogJobTelemetryV1(
        job_id=9001,
        run_attempt=1,
        source_run_id=500,
        size="jog-8vcpu",
        billed_seconds=76.0,
        billed_cost_usd=Decimal("0.005574"),
        covered_seconds=76.0,
        used_core_seconds=340.0,
        peak_cores=7.9,
        steps=[
            JogStepResourcesV1(step_number=2, step_name="Run ./actions/setup-cached-uv", measured_seconds=35.0, avg_cores=6.4),
            JogStepResourcesV1(step_number=3, step_name="Run pytest", measured_seconds=31.0, avg_cores=3.2),
            # Out-of-range step_number not present in job.steps must be ignored.
            JogStepResourcesV1(step_number=99, step_name="Phantom step", measured_seconds=10.0, avg_cores=7.0),
        ],
    )
    report = build_report(
        repository="example/project",
        pull_request_number=None,
        run=_run(run_id=500, attempt=1),
        latest_jobs=[job],
        billing_jobs=[job],
        commit_statuses=[],
        gate_selectors=[],
        observed_at=_at(80),
        pricing_plugins=("auto",),
        extensions={EXTENSION: {"jog": JogEvidence(jobs={9001: jog_telemetry}).model_dump(mode="json")}},
    )
    (allocated,) = allocation.collect(
        report.billing_jobs, [], None, "", pricing_plugins=("auto",), evidence={9001: jog_telemetry}, run_id=500
    )
    assert allocated.cpu_allocation is not None
    assert [row.step_number for row in allocated.cpu_allocation.steps] == [2, 3]

    # Simulate an older saved report whose cpu_allocation had no `steps` populated yet.
    legacy_job = allocated.model_copy(
        update={"cpu_allocation": allocated.cpu_allocation.model_copy(update={"steps": []})}
    )
    replayed = CiObservabilityReportV1.model_validate_json(
        report.model_copy(update={"billing_jobs": [legacy_job]}).model_dump_json()
    )
    diag = analyze_report(replayed)
    tests_diag = diag.jobs[0]
    phases = {p.phase: p for p in tests_diag.phases}

    assert tests_diag.cpu.peak_sampled_cores == pytest.approx(7.9)
    assert tests_diag.cpu.peak_scope == CpuScope.JOB
    assert tests_diag.cpu.peak_phase is None
    assert "peak_step_attribution_unavailable" in tests_diag.missing_evidence
    assert phases[StepPhase.SETUP].average_cores == pytest.approx(6.4)
    assert phases[StepPhase.WORK].average_cores == pytest.approx(3.2)
    assert any(
        f.kind == BottleneckKind.PEAK_CPU_OUTSIDE_STEP and f.step_number == 2 and f.phase == StepPhase.SETUP
        for f in diag.findings
    )

    # Wrong run_attempt on provider evidence must be rejected (never applied to attempt 1).
    wrong_attempt = jog_telemetry.model_copy(update={"run_attempt": 2})
    bad_report = report.model_copy(
        update={
            "billing_jobs": [legacy_job],
            "extensions": {EXTENSION: {"jog": JogEvidence(jobs={9001: wrong_attempt}).model_dump(mode="json")}},
        }
    )
    bad_diag = analyze_report(bad_report)
    assert all(step.cpu_covered_seconds == 0.0 for step in bad_diag.jobs[0].steps)


def test_unlocalized_job_peak_without_higher_other_step_does_not_claim_peak_outside_step() -> None:
    """INVARIANT: A job-wide peak with no step peak attribution and lower setup average must not
    falsely emit PEAK_CPU_OUTSIDE_STEP."""
    job = _job(
        9002,
        "Tests",
        0,
        60,
        created=0,
        labels=["jog-8vcpu"],
        runner_name="jog-vm-2",
        steps=[
            _step(1, "Run ./actions/setup-cached-uv", 0, 20),
            _step(2, "Run pytest", 20, 60),
        ],
    )
    telemetry = JogJobTelemetryV1(
        size="jog-8vcpu",
        billed_seconds=60.0,
        billed_cost_usd=Decimal("0.004400"),
        covered_seconds=60.0,
        used_core_seconds=180.0,
        peak_cores=7.8,
        steps=[
            JogStepResourcesV1(step_number=1, step_name="Run ./actions/setup-cached-uv", measured_seconds=20.0, avg_cores=1.5),
            JogStepResourcesV1(step_number=2, step_name="Run pytest", measured_seconds=40.0, avg_cores=3.5),
        ],
    )
    report = build_report(
        repository="example/project",
        pull_request_number=None,
        run=_run(),
        latest_jobs=[job],
        billing_jobs=[job],
        commit_statuses=[],
        gate_selectors=[],
        observed_at=_at(65),
        pricing_plugins=("auto",),
    )
    (allocated,) = allocation.collect(
        report.billing_jobs, [], None, "", pricing_plugins=("auto",), evidence={9002: telemetry}
    )
    diag = analyze_report(report.model_copy(update={"latest_attempt_jobs": [allocated], "billing_jobs": [allocated]}))
    assert not any(f.kind == BottleneckKind.PEAK_CPU_OUTSIDE_STEP for f in diag.findings)


def test_missing_and_edge_evidence_stays_unknown_never_zero() -> None:
    """INVARIANT: Unavailable reports, missing timestamps, missing created_at, skipped jobs,
    accrued jobs, overlapping steps, and unmatched shard pools stay explicit."""
    unavailable = build_unavailable_report(
        repository="example/project",
        run_id=1,
        run_attempt=1,
        head_sha=HEAD_SHA,
        pull_request_number=None,
        observed_at=ORIGIN,
        error="API down",
    )
    diag_unavail = analyze_report(unavailable)
    assert diag_unavail.evidence_status == EvidenceStatus.UNAVAILABLE
    assert "report_collection_unavailable" in diag_unavail.missing_evidence

    overlapping_job = _job(
        1,
        "Overlap",
        0,
        20,
        created=None,
        steps=[
            _step(1, "Run pytest", 0, 12),
            _step(2, "Run ruff check", 8, 18),  # 4s overlap with step 1; 2s post-step gap.
            _step(3, "Untimed step", None, None, status="completed", conclusion="success"),
            _step(4, "Skipped step", None, None, status="completed", conclusion="skipped"),
        ],
    )
    accrued_job = _job(2, "Running", 5, None, status="in_progress", conclusion=None)
    skipped_job = _job(3, "Skipped", None, None, status="completed", conclusion="skipped")
    prior_attempt_job = _job(4, "Overlap", 0, 15, attempt=1)
    worker_job = _job(5, "Worker", 0, 10, attempt=2, source_run_id=999, parent_run_attempt=2)

    report = build_report(
        repository="example/project",
        pull_request_number=None,
        run=_run(attempt=2),
        latest_jobs=[
            overlapping_job.model_copy(update={"run_attempt": 2}),
            accrued_job.model_copy(update={"run_attempt": 2}),
            skipped_job.model_copy(update={"run_attempt": 2}),
        ],
        billing_jobs=[
            prior_attempt_job,
            overlapping_job.model_copy(update={"run_attempt": 2}),
            accrued_job.model_copy(update={"run_attempt": 2}),
            worker_job,
        ],
        commit_statuses=[],
        gate_selectors=[],
        observed_at=_at(25),
    )
    unmatched_pool = ShardPoolMeasurement(
        run_id=500,
        run_attempt=2,
        head_sha=HEAD_SHA,
        pool="mystery:1-2",
        configured_shards=2,
        shards=[
            ShardInterval(index=1, start_seconds=0.0, end_seconds=30.0, exit_code=0),
            ShardInterval(index=2, start_seconds=0.0, end_seconds=10.0, exit_code=0),
        ],
    )
    diag = analyze_report(report.model_copy(update={"measurements": [unmatched_pool]}))
    by_name = {item.name: item for item in diag.jobs}

    assert diag.critical_path_status == EvidenceStatus.UNAVAILABLE
    assert diag.prior_attempt_job_count == 1
    assert diag.linked_worker_job_count == 1
    assert diag.skipped_job_count == 1

    ov = by_name["Overlap"]
    assert ov.step_timing_status == EvidenceStatus.PARTIAL
    assert ov.summed_step_seconds == pytest.approx(22.0)
    assert ov.covered_step_wall_seconds == pytest.approx(18.0)
    assert ov.step_overlap_seconds == pytest.approx(4.0)
    assert ov.unaccounted_gap_seconds == pytest.approx(2.0)
    assert ov.queue_seconds is None
    assert "partial_step_timestamps" in ov.missing_evidence
    assert "queue_time_unavailable" in ov.missing_evidence
    assert "unclassified_steps_present" in ov.missing_evidence

    assert "accrued_job_timing" in by_name["Running"].missing_evidence
    assert by_name["Skipped"].wall_seconds is None
    assert by_name["Skipped"].phases == []

    assert diag.shard_pools[0].match_status == ShardPoolMatchStatus.UNMATCHED
    assert diag.shard_pools[0].matched_job_id is None
    assert any(f.kind == BottleneckKind.SHARD_IMBALANCE and f.pool == "mystery:1-2" for f in diag.findings)


def test_shard_pool_matching_never_uses_fuzzy_family_or_case_guesses() -> None:
    """INVARIANT: ShardPoolMeasurement only matches an exact, unambiguous job name."""
    job_a = _job(1, "Tests (linux)", 0, 30)
    job_b = _job(2, "tests", 0, 30)
    report = build_report(
        repository="example/project",
        pull_request_number=None,
        run=_run(),
        latest_jobs=[job_a, job_b],
        billing_jobs=[job_a, job_b],
        commit_statuses=[],
        gate_selectors=[],
        observed_at=_at(35),
    )
    pool = ShardPoolMeasurement(
        run_id=500,
        run_attempt=1,
        head_sha=HEAD_SHA,
        pool="Tests:1-2",
        configured_shards=2,
        shards=[
            ShardInterval(index=1, start_seconds=0.0, end_seconds=20.0, exit_code=0),
            ShardInterval(index=2, start_seconds=0.0, end_seconds=20.0, exit_code=0),
        ],
    )
    diag = analyze_report(report.model_copy(update={"measurements": [pool]}))
    assert diag.shard_pools[0].match_status == ShardPoolMatchStatus.UNMATCHED
    assert diag.shard_pools[0].matched_job_id is None
    assert "shard_pool_job_unmatched:Tests:1-2" in diag.missing_evidence


@pytest.mark.parametrize(
    ("step_name", "prior", "expected_phase", "expected_basis", "expected_confidence"),
    [
        ("Set up job", (), StepPhase.SETUP, ClassificationBasis.EXACT_LIFECYCLE, EvidenceConfidence.AUTHORITATIVE),
        ("Initialize containers", (), StepPhase.SETUP, ClassificationBasis.EXACT_LIFECYCLE, EvidenceConfidence.AUTHORITATIVE),
        ("Complete job", (), StepPhase.TEARDOWN, ClassificationBasis.EXACT_LIFECYCLE, EvidenceConfidence.AUTHORITATIVE),
        ("Stop containers", (), StepPhase.TEARDOWN, ClassificationBasis.EXACT_LIFECYCLE, EvidenceConfidence.AUTHORITATIVE),
        (
            "Post Run actions/checkout@v7",
            ("Run actions/checkout@v7",),
            StepPhase.TEARDOWN,
            ClassificationBasis.EXACT_LIFECYCLE,
            EvidenceConfidence.AUTHORITATIVE,
        ),
        # User counterexamples: never misclassified by greedy regexes or fake Post-hook heuristics.
        ("Post invoices", (), StepPhase.UNKNOWN, ClassificationBasis.UNCLASSIFIED, EvidenceConfidence.UNKNOWN),
        ("Test setup script", (), StepPhase.MIXED, ClassificationBasis.NAME_HINT, EvidenceConfidence.LOW),
        ("Install dependencies and run tests", (), StepPhase.MIXED, ClassificationBasis.NAME_HINT, EvidenceConfidence.LOW),
        ("Plan pytest shards", (), StepPhase.UNKNOWN, ClassificationBasis.UNCLASSIFIED, EvidenceConfidence.UNKNOWN),
        # Wait is never inferred from step name alone.
        ("Wait for plan handoff", (), StepPhase.UNKNOWN, ClassificationBasis.UNCLASSIFIED, EvidenceConfidence.UNKNOWN),
        ("Wait for Postgres", (), StepPhase.UNKNOWN, ClassificationBasis.UNCLASSIFIED, EvidenceConfidence.UNKNOWN),
        # Known GitHub/CI-esta action refs are authoritative; free-form prose is low-confidence hint or unknown.
        ("Run actions/checkout@v7", (), StepPhase.SETUP, ClassificationBasis.KNOWN_ACTION, EvidenceConfidence.AUTHORITATIVE),
        ("Run actions/upload-artifact@v7", (), StepPhase.TEARDOWN, ClassificationBasis.KNOWN_ACTION, EvidenceConfidence.AUTHORITATIVE),
        ("Run uv sync --locked", (), StepPhase.SETUP, ClassificationBasis.NAME_HINT, EvidenceConfidence.LOW),
        ("Run uv run pytest -q", (), StepPhase.WORK, ClassificationBasis.NAME_HINT, EvidenceConfidence.LOW),
        ("Saleor checkout", (), StepPhase.UNKNOWN, ClassificationBasis.UNCLASSIFIED, EvidenceConfidence.UNKNOWN),
    ],
)
def test_step_phase_classification_preserves_basis_confidence_and_unknown_mixed_semantics(
    step_name: str,
    prior: tuple[str, ...],
    expected_phase: StepPhase,
    expected_basis: ClassificationBasis,
    expected_confidence: EvidenceConfidence,
) -> None:
    assert classify_step_phase(step_name, prior_step_names=frozenset(prior)) == (
        expected_phase,
        expected_basis,
        expected_confidence,
    )
    assert classify_step_phase(step_name, overrides={step_name: StepPhase.WAIT}) == (
        StepPhase.WAIT,
        ClassificationBasis.EXPLICIT_OVERRIDE,
        EvidenceConfidence.AUTHORITATIVE,
    )


def test_action_run_syncs_cpu_allocation_to_latest_jobs_and_roundtrips_cleanly(tmp_path: Path) -> None:
    """INVARIANT: action.run syncs cpu_allocation onto latest_attempt_jobs and persists
    step-level CPU and peak_scope that round-trip cleanly into analyze_report()."""
    run_meta = _run(run_id=777)
    job = _job(
        77,
        "Tests",
        0,
        76,
        created=0,
        labels=["ubuntu-24.04"],
        runner_name="GitHub Actions 1",
        steps=[
            _step(1, "Measure runner CPU", 1, 2),
            _step(2, "Run ./actions/setup-cached-uv", 2, 38),
            _step(3, "Run pytest", 38, 69),
            _step(4, "Post Measure runner CPU", 74, 75),
        ],
    )
    epoch_ms = int(ORIGIN.timestamp() * 1000)
    log = "\n".join([
        f"{_at(74.5).isoformat().replace('+00:00', 'Z')} [ci-esta-job-cpu] start_ms={epoch_ms + 1500} end_ms={epoch_ms + 74500} used_usec=120000000",
        f"{_at(39).isoformat().replace('+00:00', 'Z')} [ci-test-resource] initial cpu.stat",
        f"{_at(39.001).isoformat().replace('+00:00', 'Z')} [ci-test-resource]   usage_usec 0",
        f"{_at(69).isoformat().replace('+00:00', 'Z')} [ci-test-resource] final cpu.stat",
        f"{_at(69.001).isoformat().replace('+00:00', 'Z')} [ci-test-resource]   usage_usec 30000000",
    ])
    config = ActionConfig(
        repository="example/project",
        github_token="gh-secret",
        api_url="https://api.github.test",
        run_id=777,
        run_attempt=1,
        commit_sha=HEAD_SHA,
        pull_request_number=None,
        gate_selectors=[ActionsJobGateSelectorV1(kind=GateKind.ACTIONS_JOB, job_name="Tests")],
        repository_signals=[],
        extensions={},
        report_output=tmp_path / "report.json",
        markdown_output=tmp_path / "report.md",
        prometheus_output=tmp_path / "report.prom",
        post_sticky=False,
        append_summary=False,
        job_dependencies={"Tests": []},
    )
    with (
        patch.dict("os.environ", {"INPUT_RUNNER_CPU_LOG_STEPS": "Measure runner CPU\nRun pytest"}),
        patch.object(GitHubActionsClient, "get_run", return_value=run_meta.model_copy(update={"repository": GitHubRunRepositoryV1(private=True)})),
        patch.object(GitHubActionsClient, "list_jobs", return_value=[job]),
        patch.object(GitHubActionsClient, "list_artifacts", return_value=[]),
        patch.object(GitHubActionsClient, "job_log", return_value=log),
    ):
        assert run(config, _at(80)) == 0

    loaded = CiObservabilityReportV1.model_validate_json(config.report_output.read_text(encoding="utf-8"))
    assert loaded.latest_attempt_jobs[0].cpu_allocation is not None
    diag = analyze_report(loaded)
    assert diag.jobs[0].cpu.source == CpuSource.MIXED
    assert diag.jobs[0].cpu.peak_scope == CpuScope.STEP
    assert diag.jobs[0].cpu.peak_step_name == "Run pytest"


def test_cli_diagnose_replays_saved_report_offline_with_phase_overrides(tmp_path: Path) -> None:
    source = BENCHMARK_ROOT / "2026-10-23-toolkit" / "ci-esta-39863205566.json"
    output = tmp_path / "diag.json"
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "ci_esta.cli",
            "diagnose",
            str(source),
            "--output",
            str(output),
            "--phase-override",
            "Record admission=teardown",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    diag = RunDiagnosticsV1.model_validate_json(output.read_text(encoding="utf-8"))
    assert diag.critical_path_status == EvidenceStatus.COMPLETE
    assert diag.observed_critical_path == ["Evidence plan", "Python compatibility", "Validation gate"]
    plan_job = next(j for j in diag.jobs if j.name == "Evidence plan")
    record_step = next(s for s in plan_job.steps if s.name == "Record admission")
    assert record_step.phase == StepPhase.TEARDOWN
    assert record_step.classification_basis == ClassificationBasis.EXPLICIT_OVERRIDE
    assert record_step.classification_confidence == EvidenceConfidence.AUTHORITATIVE

    bad = subprocess.run(
        [sys.executable, "-m", "ci_esta.cli", "diagnose", str(source), "--phase-override", "Step=bogus"],
        capture_output=True,
        text=True,
    )
    assert bad.returncode == 2
    assert "unknown phase" in bad.stderr


def test_real_public_benchmark_reports_replay_cleanly_and_preserve_invariants() -> None:
    """INVARIANT: Every checked-in public ci-observability/v1 benchmark report replays cleanly
    and satisfies slack, overlap, and gap conservation laws."""
    replayed = 0
    for path in sorted(BENCHMARK_ROOT.rglob("*.json")):
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not (isinstance(raw, dict) and raw.get("schema_version") == "ci-observability/v1"):
            continue
        report = CiObservabilityReportV1.model_validate(raw)
        diag = analyze_report(report)
        replayed += 1

        if diag.critical_path_status == EvidenceStatus.COMPLETE:
            by_name = {job.name: job for job in diag.jobs}
            for cp_name in diag.observed_critical_path:
                assert by_name[cp_name].critical_path.observed_slack_seconds == pytest.approx(0.0)
        if diag.summed_job_wall_seconds is not None and diag.active_union_wall_seconds is not None:
            assert diag.job_overlap_seconds == pytest.approx(
                max(0.0, diag.summed_job_wall_seconds - diag.active_union_wall_seconds), abs=0.01
            )
        for job in diag.jobs:
            if job.unaccounted_gap_seconds is not None:
                assert (
                    (job.pre_first_step_gap_seconds or 0.0)
                    + (job.inter_step_gap_seconds or 0.0)
                    + (job.post_last_step_gap_seconds or 0.0)
                ) == pytest.approx(job.unaccounted_gap_seconds, abs=0.01)

    assert replayed == 19

    # Real run replay: ci-esta-39863205566 (33s job waiting on 36s Evidence plan handoff).
    ci_esta_diag = analyze_report(
        CiObservabilityReportV1.model_validate_json(
            (BENCHMARK_ROOT / "2026-10-23-toolkit" / "ci-esta-39863205566.json").read_text(encoding="utf-8")
        )
    )
    assert any(
        f.kind == BottleneckKind.UPSTREAM_HANDOFF_WAIT
        and f.job_name == "Python compatibility"
        and f.on_observed_critical_path is True
        and f.impact_seconds == pytest.approx(36.0)
        for f in ci_esta_diag.findings
    )

    # Real run replay: obligation-39866009916 (82s workflow scheduling + 69s runner queue).
    obligation_diag = analyze_report(
        CiObservabilityReportV1.model_validate_json(
            (BENCHMARK_ROOT / "2026-10-23-critical-execution" / "obligation-39866009916.json").read_text(encoding="utf-8")
        )
    )
    assert any(
        f.kind == BottleneckKind.WORKFLOW_SCHEDULING_DELAY
        and f.job_name == "select-tests"
        and f.impact_seconds == pytest.approx(82.0)
        for f in obligation_diag.findings
    )
    assert any(
        f.kind == BottleneckKind.RUNNER_QUEUE_WAIT
        and f.job_name == "demos"
        and f.impact_seconds == pytest.approx(69.0)
        for f in obligation_diag.findings
    )
    saleor_job = next(j for j in obligation_diag.jobs if j.name == "saleor")
    saleor_checkout = next(s for s in saleor_job.steps if s.name == "Saleor checkout")
    assert saleor_checkout.phase == StepPhase.UNKNOWN

    # Real run replay: obligation-39869242309 (10s unaccounted gap inside 37s actions job).
    gap_diag = analyze_report(
        CiObservabilityReportV1.model_validate_json(
            (BENCHMARK_ROOT / "2026-10-23-critical-execution" / "obligation-39869242309.json").read_text(encoding="utf-8")
        )
    )
    assert any(
        f.kind == BottleneckKind.UNACCOUNTED_JOB_TIME
        and f.job_name == "actions"
        and f.impact_seconds == pytest.approx(10.0)
        for f in gap_diag.findings
    )


def test_prometheus_peak_straddling_steps_keeps_peak_step_unattributed(monkeypatch: pytest.MonkeyPatch) -> None:
    """INVARIANT: When a Prometheus peak scrape spans multiple steps, peak_scope stays JOB
    and peak_step_number stays None rather than guessing step ownership."""
    job = _job(
        801,
        "Tests",
        0,
        40,
        created=0,
        runner_name="pod-straddle",
        labels=["pool-8vcpu"],
        steps=[
            _step(1, "Run ./actions/setup-cached-uv", 0, 15),
            _step(2, "Run pytest", 15, 40),
        ],
    )
    report = build_report(
        repository="example/project",
        pull_request_number=None,
        run=_run(),
        latest_jobs=[job],
        billing_jobs=[job],
        commit_statuses=[],
        gate_selectors=[],
        observed_at=_at(45),
    )
    t0 = ORIGIN.timestamp()
    # Peak scrape [10..20] (7.5 cores) straddles step 1 [0..15] and step 2 [15..40].
    samples = [
        [t0 + 0, "0.0"],
        [t0 + 10, "10.0"],
        [t0 + 20, "85.0"],
        [t0 + 40, "125.0"],
    ]
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"data": {"result": [{"values": samples}]}}))
    client = httpx.Client(transport=transport)
    monkeypatch.setattr(allocation.httpx, "Client", lambda **options: client)
    rate = RunnerSkuRateV1(sku="linux_8_core", runner_label="pool-8vcpu", allocated_cores=8)
    (allocated,) = allocation.collect(report.billing_jobs, [rate], "http://prometheus", "arc-runners")
    assert allocated.cpu_allocation is not None
    assert allocated.cpu_allocation.peak_sampled_cores == pytest.approx(7.5)
    assert allocated.cpu_allocation.peak_scope == CpuScope.JOB
    assert allocated.cpu_allocation.peak_step_number is None
    assert allocated.cpu_allocation.peak_step_name is None


@pytest.mark.parametrize("skewed_created", [9.0, 21.0])
def test_clock_skewed_created_at_leaves_handoff_queue_split_unknown(skewed_created: float) -> None:
    """INVARIANT: When created_at falls outside [ready, start], handoff_delay_seconds and
    queue_seconds both stay None while post_prerequisite_delay_seconds stays exact."""
    plan = _job(1, "plan", 0, 10, created=0)
    work = _job(2, "work", 20, 30, created=skewed_created)
    gate = _job(3, "gate", 30, 31, created=30)
    report = build_report(
        repository="example/project",
        pull_request_number=None,
        run=_run(),
        latest_jobs=[plan, work, gate],
        billing_jobs=[plan, work, gate],
        commit_statuses=[],
        gate_selectors=[ActionsJobGateSelectorV1(kind=GateKind.ACTIONS_JOB, job_name="gate")],
        observed_at=_at(35),
        job_dependencies={"plan": [], "work": ["plan"], "gate": ["work"]},
    )
    diag = analyze_report(report)
    work_diag = next(j for j in diag.jobs if j.name == "work")
    assert work_diag.critical_path.post_prerequisite_delay_seconds == pytest.approx(10.0)
    assert work_diag.critical_path.handoff_delay_seconds is None
    assert work_diag.critical_path.queue_seconds is None
    assert "handoff_vs_queue_split_unavailable" in work_diag.missing_evidence


@pytest.mark.parametrize(
    "bad_identity",
    [
        {"job_id": 9999},
        {"run_attempt": 2},
        {"source_run_id": 999},
    ],
)
def test_allocation_collect_rejects_mismatched_provider_identity(bad_identity: dict[str, int]) -> None:
    """INVARIANT: allocation.collect ignores provider JobEvidence when run/attempt/job IDs disagree."""
    job = _job(
        9010,
        "Tests",
        0,
        50,
        created=0,
        labels=["jog-8vcpu"],
        runner_name="jog-vm-10",
        steps=[_step(1, "Run pytest", 0, 50)],
    )
    report = build_report(
        repository="example/project",
        pull_request_number=None,
        run=_run(run_id=500, attempt=1),
        latest_jobs=[job],
        billing_jobs=[job],
        commit_statuses=[],
        gate_selectors=[],
        observed_at=_at(55),
        pricing_plugins=("auto",),
    )
    bad_sample = JogJobTelemetryV1(
        size="jog-8vcpu",
        billed_seconds=50.0,
        billed_cost_usd=Decimal("0.003667"),
        covered_seconds=50.0,
        used_core_seconds=200.0,
        peak_cores=6.0,
        steps=[JogStepResourcesV1(step_number=1, step_name="Run pytest", measured_seconds=50.0, avg_cores=4.0)],
        **bad_identity,
    )
    (allocated,) = allocation.collect(
        report.billing_jobs,
        [],
        None,
        "",
        pricing_plugins=("auto",),
        evidence={9010: bad_sample},
        run_id=500,
    )
    assert allocated.cpu_allocation is not None
    assert allocated.cpu_allocation.covered_seconds == 0
    assert allocated.cpu_allocation.used_core_seconds is None
    assert allocated.cpu_allocation.peak_sampled_cores is None
    assert allocated.cpu_allocation.steps == []


def test_hydrate_observed_nodes_returns_unchanged_on_malformed_dangling_prerequisite() -> None:
    """INVARIANT: Malformed saved CriticalPathResult JSON with a missing prerequisite does not crash."""
    malformed = CriticalPathResult(
        status="complete",
        elapsed_seconds=10.0,
        execution_seconds=10.0,
        observed_path=["orphan"],
        execution_path=["orphan"],
        nodes=[
            PathNode(
                name="orphan",
                needs=["missing_parent"],
                conclusion="success",
                execution_seconds=10.0,
                delay_seconds=0.0,
                slack_seconds=0.0,
            )
        ],
    )
    assert hydrate_observed_nodes(malformed, {"orphan": 0.0}) == malformed.nodes


def test_scoped_operations_follow_the_runner_and_commit_even_after_renaming() -> None:
    from ci_esta.measurements import WorkloadActivity

    job = _job(9, "Matrix A", 0, 60, steps=[_step(1, "Container", 0, 60)])
    report = build_report(
        repository="example/project", pull_request_number=None, run=_run(),
        latest_jobs=[job], billing_jobs=[job], commit_statuses=[], gate_selectors=[], observed_at=_at(61),
    )
    pool = ShardPoolMeasurement(
        run_id=500, run_attempt=1, head_sha=HEAD_SHA, pool="test:1-2", job="test", runner_name=job.runner_name,
        started_at=_at(0), completed_at=_at(60), activity=WorkloadActivity.PYTEST, configured_shards=2,
        shards=[ShardInterval(index=i, start_seconds=0, end_seconds=60, exit_code=0, pytest_seconds=48) for i in (1, 2)],
    )
    for changes in ({}, {"runner_name": "another", "pool": job.name}, {"head_sha": "f" * 40, "pool": job.name}):
        result = analyze_report(report.model_copy(update={"measurements": [pool.model_copy(update=changes)]}))
        step = result.jobs[0].steps[0]
        if changes:
            assert result.shard_pools[0].matched_job_id is None
            assert step.phase == StepPhase.UNKNOWN
        else:
            assert result.shard_pools[0].matched_job_id == 9
            assert step.phase == StepPhase.WORK
            assert step.classification_basis == ClassificationBasis.STRUCTURED_EVIDENCE
