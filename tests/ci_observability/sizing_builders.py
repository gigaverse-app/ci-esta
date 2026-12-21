"""Reusable builders for historical runner sizing tests and replay fixtures."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from ci_esta.ci_observability.job_names import job_family
from ci_esta.ci_observability.models import (
    ActionsJobGateSelectorV1,
    CiObservabilityReportV1,
    GateKind,
    GitHubJobV1,
    GitHubRunV1,
    GitHubStepV1,
    RunnerSkuRateV1,
)
from ci_esta.ci_observability.providers import EXTENSION
from ci_esta.ci_observability.providers.jog_api import JogEvidence, JogJobTelemetryV1, JogStepResourcesV1
from ci_esta.ci_observability.report import build_report
from ci_esta.ci_observability.sizing.catalog import GIB, charge_runner_spec, resolve_runner_spec
from ci_esta.ci_observability.sizing.models import (
    JobSizingSampleV1,
    StepPhase,
    StepSizingSampleV1,
    WorkloadScope,
)
from ci_esta.ci_observability.work_selection import WorkDecisionV1, WorkExecutionV1, WorkSelectionV1
from ci_esta.measurements import ShardInterval, ShardPoolMeasurement

BASE_TIME = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
HEAD_SHA = "b" * 40
DEFAULT_REPO = "example-org/sample-service"
DEFAULT_WORKFLOW = "CI"


def make_sizing_sample(
    *,
    job_name: str = "unit-tests",
    run_id: int = 1000,
    job_id: int = 5000,
    run_attempt: int = 1,
    runner_label: str = "jog-8vcpu",
    runner_name: str | None = "jog-vm-1",
    repository: str = DEFAULT_REPO,
    workflow_name: str = DEFAULT_WORKFLOW,
    repository_private: bool | None = True,
    status: str = "completed",
    conclusion: str | None = "success",
    wall_seconds: float | None = 120.0,
    queue_seconds: float | None = 2.0,
    cpu_coverage: float | None = 0.98,
    avg_cores: float | None = 1.6,
    peak_cores: float | None = 2.4,
    memory_anon_peak_bytes: int | None = 4 * GIB,
    memory_peak_bytes: int | None = None,
    memory_kills: int = 0,
    slot_occupancy: float | None = None,
    configured_shards: int | None = None,
    critical_path_complete: bool = True,
    on_execution_path: bool | None = False,
    on_observed_path: bool | None = False,
    slack_seconds: float | None = 60.0,
    workload_scope: WorkloadScope = WorkloadScope.FULL,
    steps: list[StepSizingSampleV1] | None = None,
    rates: list[RunnerSkuRateV1] = (),
    pricing_plugins: tuple[str, ...] = ("auto",),
    offset_hours: int = 0,
    billed_cost_usd: Decimal | None = None,
) -> JobSizingSampleV1:
    """Build a valid, realistic JobSizingSampleV1 with consistent timing, CPU and billing fields."""
    started = BASE_TIME + timedelta(hours=offset_hours)
    completed = started + timedelta(seconds=wall_seconds) if wall_seconds is not None else None
    spec = resolve_runner_spec(
        [runner_label],
        runner_name=runner_name,
        rates=rates,
        repository_private=repository_private,
        pricing_plugins=pricing_plugins,
    )
    covered_cpu = (wall_seconds * cpu_coverage) if (wall_seconds is not None and cpu_coverage is not None) else None
    used_core_s = (avg_cores * covered_cpu) if (avg_cores is not None and covered_cpu is not None) else None
    estimated = charge_runner_spec(spec, wall_seconds) if wall_seconds is not None else None
    return JobSizingSampleV1(
        repository=repository,
        workflow_name=workflow_name,
        run_id=run_id,
        job_id=job_id,
        run_attempt=run_attempt,
        job_name=job_name,
        job_family=job_family(job_name),
        status=status,
        conclusion=conclusion,
        started_at=started,
        completed_at=completed,
        observed_at=completed or started,
        wall_seconds=wall_seconds,
        billed_seconds=wall_seconds,
        queue_seconds=queue_seconds,
        runner_labels=[runner_label],
        runner_label=spec.runner_label,
        runner_name=runner_name,
        provider=spec.provider,
        sku=spec.sku,
        repository_private=repository_private,
        allocated_cores=spec.cores,
        covered_cpu_seconds=covered_cpu,
        used_core_seconds=used_core_s,
        peak_cores=peak_cores,
        memory_anon_peak_bytes=memory_anon_peak_bytes,
        memory_peak_bytes=memory_peak_bytes,
        memory_limit_bytes=spec.memory_limit_bytes,
        memory_kills=memory_kills,
        billed_cost_usd=billed_cost_usd,
        estimated_cost_usd=estimated,
        cost_is_authoritative=billed_cost_usd is not None,
        slot_occupancy=slot_occupancy,
        configured_shards=configured_shards,
        critical_path_complete=critical_path_complete,
        on_execution_path=on_execution_path if critical_path_complete else None,
        on_observed_path=on_observed_path if critical_path_complete else None,
        slack_seconds=slack_seconds if critical_path_complete else None,
        workload_scope=workload_scope,
        steps=list(steps or []),
    )


def make_sizing_cohort(
    count: int,
    *,
    start_run_id: int = 1000,
    start_job_id: int = 5000,
    start_hour: int = 0,
    **kwargs: object,
) -> list[JobSizingSampleV1]:
    """Build ``count`` comparable sequential runs for one job + runner cohort."""
    return [
        make_sizing_sample(
            run_id=start_run_id + idx,
            job_id=start_job_id + idx,
            offset_hours=start_hour + idx,
            **kwargs,  # type: ignore[arg-type]
        )
        for idx in range(count)
    ]


def make_step_samples(
    setup_seconds: float,
    setup_cores: float,
    work_seconds: float,
    work_cores: float,
    *,
    setup_memory_bytes: int | None = None,
    work_memory_bytes: int | None = None,
) -> list[StepSizingSampleV1]:
    return [
        StepSizingSampleV1(
            step_number=1,
            step_name="Set up Python and restore cache",
            phase=StepPhase.SETUP,
            wall_seconds=setup_seconds,
            avg_cores=setup_cores,
            memory_peak_bytes=setup_memory_bytes,
        ),
        StepSizingSampleV1(
            step_number=2,
            step_name="Run test suite",
            phase=StepPhase.WORK,
            wall_seconds=work_seconds,
            avg_cores=work_cores,
            memory_peak_bytes=work_memory_bytes,
        ),
    ]


def make_jog_observability_report(
    *,
    run_id: int,
    job_id: int,
    job_name: str = "pytest-unit",
    size: str = "jog-8vcpu",
    wall_seconds: float = 120.0,
    queue_seconds: float = 2.0,
    avg_cores: float = 1.6,
    peak_cores: float = 2.2,
    memory_anon_peak_bytes: int = 4 * GIB,
    memory_kills: int = 0,
    offset_hours: int = 0,
    conclusion: str = "success",
    run_attempt: int = 1,
    include_critical_path: bool = True,
    on_critical_path: bool = False,
    peer_job_wall_seconds: float = 240.0,
    include_shard_pool: bool = False,
    include_jog_steps: bool = True,
    selected_work: tuple[int, int] | None = None,
) -> CiObservabilityReportV1:
    """Build a complete CiObservabilityReportV1 with real JogEvidence, critical path, and optional measurements."""
    created = BASE_TIME + timedelta(hours=offset_hours)
    started = created + timedelta(seconds=queue_seconds)
    completed = started + timedelta(seconds=wall_seconds)
    setup_s = min(6.0, wall_seconds * 0.1)
    work_s = max(1.0, wall_seconds - setup_s)

    target_job = GitHubJobV1(
        id=job_id,
        name=job_name,
        run_attempt=run_attempt,
        status="completed",
        conclusion=conclusion,
        created_at=created,
        started_at=started,
        completed_at=completed,
        labels=[size],
        runner_name=f"jog-host-{job_id}",
        steps=[
            GitHubStepV1(
                number=1,
                name="Restore uv cache",
                status="completed",
                conclusion="success",
                started_at=started,
                completed_at=started + timedelta(seconds=setup_s),
            ),
            GitHubStepV1(
                number=2,
                name="Run pytest",
                status="completed",
                conclusion=conclusion,
                started_at=started + timedelta(seconds=setup_s),
                completed_at=completed,
            ),
        ],
    )
    jobs = [target_job]
    job_deps: dict[str, list[str]] = {}
    if include_critical_path:
        peer_wall = wall_seconds * 0.5 if on_critical_path else peer_job_wall_seconds
        peer_completed = started + timedelta(seconds=peer_wall)
        gate_start = max(completed, peer_completed)
        gate_end = gate_start + timedelta(seconds=2)
        peer_job = GitHubJobV1(
            id=job_id + 100_000,
            name="integration-suite",
            run_attempt=run_attempt,
            status="completed",
            conclusion="success",
            created_at=created,
            started_at=started,
            completed_at=peer_completed,
            labels=["jog-4vcpu"],
            runner_name=f"jog-peer-{job_id}",
        )
        gate_job = GitHubJobV1(
            id=job_id + 200_000,
            name="Validation gate",
            run_attempt=run_attempt,
            status="completed",
            conclusion="success",
            created_at=gate_start,
            started_at=gate_start,
            completed_at=gate_end,
            labels=["jog"],
            runner_name=f"jog-gate-{job_id}",
        )
        jobs.extend([peer_job, gate_job])
        job_deps = {job_name: [], "integration-suite": [], "Validation gate": [job_name, "integration-suite"]}

    run_meta = GitHubRunV1(
        id=run_id,
        name=DEFAULT_WORKFLOW,
        run_attempt=run_attempt,
        status="completed",
        conclusion=conclusion,
        created_at=created,
        run_started_at=created,
        head_sha=HEAD_SHA,
        path=".github/workflows/ci.yml",
        repository={"private": True},
    )
    spec = resolve_runner_spec([size], runner_name=f"jog-host-{job_id}", repository_private=True)
    billed_cost = charge_runner_spec(spec, wall_seconds)
    assert billed_cost is not None
    jog_steps = (
        [
            JogStepResourcesV1(
                step_number=1,
                step_name="Restore uv cache",
                measured_seconds=setup_s,
                avg_cores=min(peak_cores, spec.cores or peak_cores),
                memory_peak_bytes=memory_anon_peak_bytes // 2,
            ),
            JogStepResourcesV1(
                step_number=2,
                step_name="Run pytest",
                measured_seconds=work_s,
                avg_cores=avg_cores,
                memory_peak_bytes=memory_anon_peak_bytes,
            ),
        ]
        if include_jog_steps
        else []
    )
    evidence = JogEvidence(
        jobs={
            job_id: JogJobTelemetryV1(
                size=size,
                billed_seconds=wall_seconds,
                billed_cost_usd=billed_cost,
                covered_seconds=wall_seconds,
                used_core_seconds=avg_cores * wall_seconds,
                peak_cores=peak_cores,
                memory_anon_peak_bytes=memory_anon_peak_bytes,
                memory_peak_bytes=memory_anon_peak_bytes + GIB,
                memory_limit_bytes=spec.memory_limit_bytes,
                memory_kills=memory_kills,
                steps=jog_steps,
            )
        }
    )
    measurements = []
    if include_shard_pool:
        measurements.append(
            ShardPoolMeasurement(
                run_id=run_id,
                run_attempt=run_attempt,
                head_sha=HEAD_SHA,
                pool=job_name,
                configured_shards=4,
                cpu_count=int(spec.cores or 8),
                shards=[
                    ShardInterval(index=i, start_seconds=0.0, end_seconds=work_s * (0.85 + 0.03 * i), exit_code=0)
                    for i in range(1, 5)
                ],
            )
        )
    work_selection = None
    if selected_work is not None:
        sel, total = selected_work
        is_full = sel >= total
        executed = [f"tests/test_{idx}.py" for idx in range(sel)]
        work_selection = WorkSelectionV1(
            provider="pytest",
            run_id=run_id,
            run_attempt=run_attempt,
            head_sha=HEAD_SHA,
            input_identity="main",
            fallback=False,
            decisions=[
                WorkDecisionV1(
                    name=job_name,
                    decision="run",
                    reason="full suite" if is_full else "selected",
                    execution=WorkExecutionV1(
                        mode="full" if is_full else "scoped",
                        status="passed",
                        total_files=total,
                        executed_files=executed,
                        tested_sha=HEAD_SHA,
                        runtime="python 3.14",
                    ),
                )
            ],
        )
    report = build_report(
        repository=DEFAULT_REPO,
        pull_request_number=12,
        run=run_meta,
        latest_jobs=jobs,
        billing_jobs=jobs,
        commit_statuses=[],
        gate_selectors=(
            [ActionsJobGateSelectorV1(kind=GateKind.ACTIONS_JOB, job_name="Validation gate")]
            if include_critical_path
            else []
        ),
        observed_at=completed + timedelta(seconds=5),
        pricing_plugins=("auto",),
        extensions={EXTENSION: {"jog": evidence.model_dump(mode="json")}},
        job_dependencies=job_deps,
    )
    return report.model_copy(update={"measurements": measurements, "work_selection": work_selection})
