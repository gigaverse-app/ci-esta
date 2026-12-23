from datetime import datetime, timedelta, timezone
from decimal import Decimal

from ci_esta.ci_observability.bottlenecks import critical_path_delay_breakdown
from ci_esta.ci_observability.critical_path import CriticalPathResult, PathNode
from ci_esta.ci_observability.efficiency import render_cost_diagnostics, render_shard_diagnostics
from ci_esta.ci_observability.models import (
    CiObservabilityReportV1,
    CollectionStatus,
    CpuScope,
    CpuSource,
    GateKind,
    ObservedGateV1,
    ObservedJobV1,
    ObservedStepV1,
    OverlappingRunCostV1,
    OverlappingRunnerCostV1,
    RunnerCostV1,
    RunnerCpuAllocation,
    RunnerSkuCostV1,
    RunProvenanceV1,
    TimingStatus,
)
from ci_esta.ci_observability.runner_sizing import render_cpu_diagnostics
from ci_esta.ci_observability.timeline import render_slow_steps, render_waterfall
from ci_esta.measurements import ShardInterval, ShardPoolMeasurement

T0 = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)
HEAD = "a" * 40


def _job(
    job_id: int,
    name: str,
    *,
    start_s: float | None = 10.0,
    wall_s: float | None = 30.0,
    queue_s: float | None = 10.0,
    status: str = "completed",
    conclusion: str | None = "success",
    labels: list[str] | None = None,
    cpu: RunnerCpuAllocation | None = None,
    steps: list[ObservedStepV1] | None = None,
) -> ObservedJobV1:
    started = T0 + timedelta(seconds=start_s) if start_s is not None else None
    completed = (
        started + timedelta(seconds=wall_s)
        if started is not None and wall_s is not None and status == "completed"
        else None
    )
    queued_off = (start_s - queue_s) if (start_s is not None and queue_s is not None) else None
    end_off = (start_s + wall_s) if (start_s is not None and wall_s is not None) else None
    rounded = max(1, int((wall_s + 59.999) // 60)) if wall_s is not None else None
    return ObservedJobV1(
        job_id=job_id,
        name=name,
        run_attempt=1,
        status=status,
        conclusion=conclusion,
        timing_status=TimingStatus.COMPLETE if completed else (TimingStatus.ACCRUED if status == "in_progress" else TimingStatus.NOT_TIMED),
        started_at=started,
        completed_at=completed,
        wall_seconds=wall_s,
        start_offset_seconds=start_s,
        end_offset_seconds=end_off,
        queued_offset_seconds=queued_off,
        queue_seconds=queue_s,
        rounded_minutes=rounded,
        rounding_waste_seconds=0.0 if rounded else None,
        seconds_to_save_minute=0.0 if rounded else None,
        seconds_until_next_minute=0.0 if rounded else None,
        runner_labels=labels if labels is not None else ["jog"],
        runner_name="runner-1" if started else None,
        runner_group_name="Default" if started else None,
        cpu_allocation=cpu,
        steps=steps or [],
    )


def _report(
    *,
    jobs: list[ObservedJobV1],
    gates: list[ObservedGateV1] | None = None,
    measurements: list[ShardPoolMeasurement] | None = None,
    cost: RunnerCostV1 | None = None,
    critical_path: CriticalPathResult | None = None,
    overlap: OverlappingRunnerCostV1 | None = None,
    status: CollectionStatus = CollectionStatus.COMPLETE,
    errors: list[str] | None = None,
) -> CiObservabilityReportV1:
    return CiObservabilityReportV1(
        collection_status=status,
        collection_errors=errors or [],
        provenance=RunProvenanceV1(
            repository="example/repo",
            workflow_name="CI",
            run_id=500,
            run_attempt=1,
            head_sha=HEAD,
            pull_request_number=7,
            workflow_created_at=T0,
            workflow_run_started_at=T0,
            observed_at=T0 + timedelta(seconds=300),
        ),
        latest_attempt_jobs=jobs,
        billing_jobs=jobs,
        required_gates=gates or [],
        merge_ready_from_creation_seconds=200.0 if status == CollectionStatus.COMPLETE else None,
        merge_ready_from_run_start_seconds=200.0 if status == CollectionStatus.COMPLETE else None,
        workflow_initial_queue_seconds=0.0,
        workflow_job_admission_delay_seconds=10.0,
        merge_ready_after_job_admission_seconds=190.0,
        longest_latest_job_name=jobs[0].name if jobs else None,
        longest_latest_job_seconds=jobs[0].wall_seconds if jobs else None,
        runner_cost=cost
        or RunnerCostV1(
            raw_runner_seconds=120.0,
            estimated_rounded_runner_minutes=2,
            rounding_waste_seconds=0.0,
            billed_attempts=[1],
            by_sku=[
                RunnerSkuCostV1(
                    sku="jog:list_20261220_jog",
                    runner_label="jog",
                    usd_per_minute=Decimal("0.0012"),
                    raw_runner_seconds=120.0,
                    estimated_rounded_runner_minutes=2,
                    rounding_waste_seconds=0.0,
                    estimated_cost_usd=Decimal("0.002400"),
                )
            ],
            estimated_cost_usd=Decimal("0.002400"),
        ),
        overlapping_prior_runner_cost=overlap or OverlappingRunnerCostV1(),
        measurements=measurements or [],
        critical_path=critical_path,
    )


def test_failed_shard_bars_highlight_failure_and_withhold_rebalance_ceiling() -> None:
    pool = ShardPoolMeasurement(
        run_id=500,
        run_attempt=1,
        head_sha=HEAD,
        pool="test-runner:1-4",
        configured_shards=4,
        cpu_count=4,
        shards=[
            ShardInterval(index=1, start_seconds=0.0, end_seconds=24.0, exit_code=0),
            ShardInterval(index=2, start_seconds=0.0, end_seconds=21.0, exit_code=0),
            ShardInterval(index=3, start_seconds=0.0, end_seconds=21.0, exit_code=0),
            ShardInterval(index=4, start_seconds=0.0, end_seconds=115.0, exit_code=1),
        ],
    )
    rendered = "\n".join(render_shard_diagnostics(_report(jobs=[], measurements=[pool])))
    assert "1 shard failed" in rendered
    assert "Shard `4` · **failed (exit 1)**" in rendered
    assert "bar-fail.svg" in rendered
    assert "Rebalance ceiling withheld on failed shard pool." in rendered
    assert "Theoretical shard-wall ceiling" not in rendered


def test_eight_shard_imbalanced_pool_shows_bars_and_qualified_shard_ceiling() -> None:
    pool = ShardPoolMeasurement(
        run_id=500,
        run_attempt=1,
        head_sha=HEAD,
        pool="test-runner:1-8",
        configured_shards=8,
        cpu_count=16,
        shards=[
            ShardInterval(index=1, start_seconds=0.0, end_seconds=53.0, exit_code=0),
            *[ShardInterval(index=i, start_seconds=0.0, end_seconds=19.0, exit_code=0) for i in range(2, 9)],
        ],
    )
    rendered = "\n".join(render_shard_diagnostics(_report(jobs=[], measurements=[pool])))
    assert "Uneven finish" in rendered
    assert "Shard `1` · slowest" in rendered
    assert "Theoretical shard-wall ceiling: **up to 30s**" in rendered
    assert "not an end-to-end saving" in rendered


def test_thirty_two_shard_pool_uses_histogram_and_nested_raw_timings() -> None:
    pool = ShardPoolMeasurement(
        run_id=500,
        run_attempt=1,
        head_sha=HEAD,
        pool="test-runner:1-32",
        configured_shards=32,
        cpu_count=32,
        shards=[
            ShardInterval(index=i, start_seconds=0.0, end_seconds=110.0 + (i % 15), exit_code=0)
            for i in range(1, 33)
        ],
    )
    rendered = "\n".join(render_shard_diagnostics(_report(jobs=[], measurements=[pool])))
    assert "Even finish" in rendered
    assert "| Duration bucket | Distribution | Shards |" in rendered
    assert "<details><summary>All 32 shards (raw timings)</summary>" in rendered
    assert "Theoretical shard-wall ceiling" not in rendered

    failing_pool = ShardPoolMeasurement(
        run_id=500,
        run_attempt=1,
        head_sha=HEAD,
        pool="test-runner:1-20",
        configured_shards=20,
        cpu_count=32,
        shards=[
            ShardInterval(index=i, start_seconds=0.0, end_seconds=120.0 if i == 17 else 25.0, exit_code=1 if i == 17 else 0)
            for i in range(1, 21)
        ],
    )
    failing_rendered = "\n".join(render_shard_diagnostics(_report(jobs=[], measurements=[failing_pool])))
    assert "Failed shards: shard `17` (exit 1, 2m 0s)." in failing_rendered
    assert "(1 failed)" in failing_rendered


def test_incomplete_or_staggered_pool_withholds_rebalance_ceiling() -> None:
    incomplete = ShardPoolMeasurement(
        run_id=500,
        run_attempt=1,
        head_sha=HEAD,
        pool="test-runner:1-4",
        configured_shards=4,
        cpu_count=4,
        shards=[
            ShardInterval(index=1, start_seconds=0.0, end_seconds=60.0, exit_code=0),
            ShardInterval(index=2, start_seconds=0.0, end_seconds=15.0, exit_code=0),
        ],
    )
    staggered = ShardPoolMeasurement(
        run_id=500,
        run_attempt=1,
        head_sha=HEAD,
        pool="test-runner:5-6",
        configured_shards=2,
        cpu_count=2,
        shards=[
            ShardInterval(index=1, start_seconds=0.0, end_seconds=60.0, exit_code=0),
            ShardInterval(index=2, start_seconds=20.0, end_seconds=35.0, exit_code=0),
        ],
    )
    rendered = "\n".join(render_shard_diagnostics(_report(jobs=[], measurements=[incomplete, staggered])))
    assert "Partial shard data" in rendered
    assert "Staggered starts" in rendered
    assert "Theoretical shard-wall ceiling" not in rendered


def test_cpu_diagnostics_drops_empty_peak_explains_missing_once_and_omits_custom_grades() -> None:
    measured_big = _job(
        1,
        "Test unit behavior / Test unit behavior · runner",
        wall_s=163.0,
        labels=["jog-32vcpu"],
        cpu=RunnerCpuAllocation(
            pool="jog-32vcpu",
            cores=32,
            occupied_seconds=163.0,
            covered_seconds=156.0,
            used_core_seconds=3697.0,
            source=CpuSource.JOB_COUNTER,
            coverage_scope=CpuScope.JOB,
        ),
    )
    measured_small = _job(
        2,
        "Build image for tests",
        wall_s=81.0,
        labels=["jog-4vcpu"],
        cpu=RunnerCpuAllocation(
            pool="jog-4vcpu",
            cores=4,
            occupied_seconds=81.0,
            covered_seconds=74.0,
            used_core_seconds=40.0,
            source=CpuSource.JOB_COUNTER,
            coverage_scope=CpuScope.JOB,
        ),
    )
    unmeasured = _job(
        3,
        "Resolve backend check gate",
        wall_s=11.0,
        labels=["jog"],
        cpu=RunnerCpuAllocation(pool="jog", cores=2, occupied_seconds=11.0),
    )
    failed_job = _job(
        4,
        "Lint OpenAPI compatibility",
        wall_s=40.0,
        labels=["jog"],
        conclusion="failure",
        cpu=RunnerCpuAllocation(
            pool="jog",
            cores=2,
            occupied_seconds=40.0,
            covered_seconds=38.0,
            used_core_seconds=16.0,
            source=CpuSource.JOB_COUNTER,
            coverage_scope=CpuScope.JOB,
        ),
    )
    sparse_job = _job(
        5,
        "Plan test paths",
        wall_s=50.0,
        labels=["jog"],
        cpu=RunnerCpuAllocation(
            pool="jog",
            cores=2,
            occupied_seconds=50.0,
            covered_seconds=24.0,
            used_core_seconds=10.0,
            source=CpuSource.JOB_COUNTER,
            coverage_scope=CpuScope.JOB,
        ),
    )
    rendered = "\n".join(
        render_cpu_diagnostics(_report(jobs=[measured_big, measured_small, unmeasured, failed_job, sparse_job]))
    )
    assert "| Peak |" not in rendered
    assert "| Finding |" not in rendered
    assert "Average only (no peak)" not in rendered
    assert "Well-utilized" not in rendered
    assert "Low avg CPU" not in rendered
    assert "CPU usage unknown" not in rendered
    assert "**Lint OpenAPI compatibility** · failed" in rendered
    assert "sampled 48% of the time" in rendered
    assert "Peak CPU omitted:" in rendered
    assert "1 job had no CPU probe: <code>Resolve backend check gate</code> (11s)." in rendered
    assert "of 5m 45s occupied across 5 jobs" in rendered


def test_cpu_diagnostics_with_zero_samples_renders_single_honest_note() -> None:
    jobs = [
        _job(1, "Plan", wall_s=20.0, cpu=RunnerCpuAllocation(pool="jog", cores=2, occupied_seconds=20.0)),
        _job(2, "Scan", wall_s=30.0, cpu=RunnerCpuAllocation(pool="jog-4vcpu", cores=4, occupied_seconds=30.0)),
    ]
    rendered = "\n".join(render_cpu_diagnostics(_report(jobs=jobs)))
    assert "No CPU samples recorded across 2 jobs (<code>jog</code>, <code>jog-4vcpu</code>)." in rendered
    assert "| Job" not in rendered


def test_cost_diagnostics_handles_unpriced_and_overlap_honestly() -> None:
    cost = RunnerCostV1(
        raw_runner_seconds=180.0,
        estimated_rounded_runner_minutes=4,
        rounding_waste_seconds=60.0,
        billed_attempts=[1, 2],
        by_sku=[
            RunnerSkuCostV1(
                sku="github_public_actions_linux",
                runner_label="ubuntu-latest",
                usd_per_minute=Decimal("0"),
                raw_runner_seconds=60.0,
                estimated_rounded_runner_minutes=1,
                rounding_waste_seconds=0.0,
                estimated_cost_usd=Decimal("0"),
            )
        ],
        unpriced_rounded_runner_minutes=3,
        estimated_cost_usd=None,
    )
    overlap = OverlappingRunnerCostV1(
        runs=[
            OverlappingRunCostV1(
                run_id=499,
                head_sha=HEAD,
                conclusion="cancelled",
                created_at=T0 - timedelta(seconds=60),
                updated_at=T0 + timedelta(seconds=10),
                runner_cost=RunnerCostV1(
                    raw_runner_seconds=45.0,
                    estimated_rounded_runner_minutes=1,
                    rounding_waste_seconds=15.0,
                    billed_attempts=[1],
                ),
            )
        ],
        raw_runner_seconds=45.0,
        estimated_rounded_runner_minutes=1,
        rounding_waste_seconds=15.0,
    )
    rendered = "\n".join(render_cost_diagnostics(_report(jobs=[_job(1, "Tests", wall_s=60.0)], cost=cost, overlap=overlap)))
    assert "Estimated runner cost: withheld" in rendered
    assert "3 rounded runner min had no matching SKU" in rendered
    assert "Includes workflow attempts: 1, 2." in rendered
    assert "Overlapping prior PR runs (not added to this run): 1 run" in rendered
    assert "not an invoice" in rendered


def test_waterfall_identifies_failure_path_wait_in_text_and_escapes_hostile_names() -> None:
    plan = _job(1, "Plan | <script>x</script>", start_s=10.0, wall_s=30.0, queue_s=10.0)
    failing = _job(
        2,
        "Unit `tests`",
        start_s=47.0,
        wall_s=100.0,
        queue_s=7.0,
        conclusion="failure",
        steps=[
            ObservedStepV1(
                number=1,
                name="Run | `pytest` <b>bad</b>",
                status="completed",
                conclusion="failure",
                started_at=T0 + timedelta(seconds=50),
                completed_at=T0 + timedelta(seconds=145),
                timing_status=TimingStatus.COMPLETE,
                wall_seconds=95.0,
            )
        ],
    )
    gate = _job(3, "Check gate", start_s=158.0, wall_s=10.0, queue_s=10.0, conclusion="failure")
    skipped = _job(4, "Skipped lane", start_s=None, wall_s=None, queue_s=None, conclusion="skipped")
    cp = CriticalPathResult(
        status="complete",
        elapsed_seconds=168.0,
        execution_seconds=140.0,
        observed_path=[plan.name, failing.name, gate.name],
        execution_path=[plan.name, failing.name, gate.name],
        nodes=[
            PathNode(name=plan.name, needs=[], conclusion="success", execution_seconds=30.0, delay_seconds=10.0, slack_seconds=0.0),
            PathNode(name=failing.name, needs=[plan.name], conclusion="failure", execution_seconds=100.0, delay_seconds=7.0, slack_seconds=0.0),
            PathNode(name=gate.name, needs=[failing.name], conclusion="failure", execution_seconds=10.0, delay_seconds=11.0, slack_seconds=0.0),
        ],
    )
    report = _report(
        jobs=[plan, failing, gate, skipped],
        gates=[
            ObservedGateV1(
                kind=GateKind.ACTIONS_JOB,
                identity=gate.name,
                display_name=gate.name,
                status="completed",
                conclusion="failure",
                matched=True,
                observed_job_id=gate.job_id,
                completed_at=gate.completed_at,
                elapsed_from_creation_seconds=168.0,
                elapsed_from_run_start_seconds=168.0,
                direct_prerequisites=[],
            )
        ],
        critical_path=cp,
    )

    breakdown = critical_path_delay_breakdown(report)
    assert breakdown is not None
    assert breakdown.queue_seconds == 27.0
    assert breakdown.handoff_seconds == 1.0

    wf = "\n".join(render_waterfall(report))
    assert "✕" in wf and "failed · critical path" in wf
    assert "failed · gate · critical path" in wf
    assert "◆" in wf and "critical path" in wf
    assert "7s&nbsp;wait" in wf
    assert "27s in runner queue + 1s handoff" in wf
    assert "<script>" not in wf

    steps = "\n".join(render_slow_steps(report))
    assert "✕ ``Run \\| `pytest` <b>bad</b>``" in steps
    assert "| **1m&nbsp;35s** | 95% |" in steps
    assert "Step timing unavailable for 2 active jobs." in steps
    assert "1 skipped job not run." in steps
    assert "<script>" not in steps


def test_waterfall_bounds_large_matrix_well_under_github_limit() -> None:
    jobs = [_job(i, f"Shard matrix ({i})", start_s=5.0, wall_s=40.0 + (i % 20), queue_s=5.0) for i in range(1, 81)]
    rendered = "\n".join(render_waterfall(_report(jobs=jobs), max_jobs=40))
    assert "+40 additional parallel jobs omitted" in rendered
    assert len(rendered) < 35_000
