"""End-to-end sticky rendering and invariant tests for Shard balance and Runner sizing."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from ci_esta.ci_observability.models import (
    ActionsJobGateSelectorV1,
    GateKind,
    GitHubJobV1,
    GitHubRunV1,
    GitHubStepV1,
    RunnerCpuAllocation,
    RunnerSkuRateV1,
)
from ci_esta.ci_observability.providers import EXTENSION as PROVIDER_EXTENSION
from ci_esta.ci_observability.providers.jog_api import JogEvidence, JogJobTelemetryV1
from ci_esta.ci_observability.report import build_report, render_markdown
from ci_esta.ci_observability.runner_sizing import (
    RUNNER_SIZING_EXTENSION,
    PhaseCpuSummaryV1,
    RunnerSizingEvidenceV1,
    SavingsBasis,
    SizingOpportunityV1,
    equal_time_price_saving_pct,
    meets_opportunity_threshold,
)
from ci_esta.measurements import ShardInterval, ShardPoolMeasurement, WorkloadActivity

HEAD_SHA = "a" * 40
BASE_TIME = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
RUN_ID = 701
RUN_ATTEMPT = 1
REPOSITORY = "example-org/example-repo"
EIGHT_CORES = 8
FOUR_CORES = 4
JOG_8_RATE = Decimal("0.0044")
JOG_4_RATE = Decimal("0.0024")
GH_8_RATE = Decimal("0.022")
GH_4_RATE = Decimal("0.012")
EXPECTED_8_TO_4_SAVING_PCT = Decimal("1000") / Decimal("22")  # 45.4545...%


def _make_job(
    job_id: int,
    name: str,
    *,
    seconds: float = 60.0,
    labels: list[str] | None = None,
    runner_name: str = "jog-vm-1",
    attempt: int = RUN_ATTEMPT,
    conclusion: str | None = "success",
) -> GitHubJobV1:
    return GitHubJobV1(
        id=job_id,
        name=name,
        run_attempt=attempt,
        status="completed",
        conclusion=conclusion,
        created_at=BASE_TIME,
        started_at=BASE_TIME,
        completed_at=BASE_TIME + timedelta(seconds=seconds),
        labels=labels if labels is not None else ["jog-8vcpu"],
        runner_name=runner_name,
    )


def _make_report(
    jobs: list[GitHubJobV1],
    *,
    billing_jobs: list[GitHubJobV1] | None = None,
    allocations: dict[int, RunnerCpuAllocation] | None = None,
    measurements: list[ShardPoolMeasurement] | None = None,
    extensions: dict[str, object] | None = None,
    rates: list[RunnerSkuRateV1] | None = None,
    pricing_plugins: tuple[str, ...] = ("auto",),
    private: bool | None = True,
    run_attempt: int = RUN_ATTEMPT,
    gate_job: str | None = None,
):
    run = GitHubRunV1(
        id=RUN_ID,
        name="CI",
        run_attempt=run_attempt,
        status="completed",
        conclusion="success",
        created_at=BASE_TIME,
        run_started_at=BASE_TIME,
        head_sha=HEAD_SHA,
        repository={"private": private} if private is not None else None,
    )
    observed_at = max(
        (job.completed_at for job in (billing_jobs or jobs) if job.completed_at is not None),
        default=BASE_TIME + timedelta(seconds=60),
    )
    gates = (
        [ActionsJobGateSelectorV1(kind=GateKind.ACTIONS_JOB, job_name=gate_job)]
        if gate_job
        else []
    )
    built = build_report(
        repository=REPOSITORY,
        pull_request_number=42,
        run=run,
        latest_jobs=jobs,
        billing_jobs=billing_jobs if billing_jobs is not None else jobs,
        commit_statuses=[],
        gate_selectors=gates,
        observed_at=observed_at,
        extensions=extensions,
        runner_sku_rates=rates,
        pricing_plugins=pricing_plugins,
    )
    updates: dict[str, object] = {}
    if allocations:
        updates["billing_jobs"] = [
            job.model_copy(update={"cpu_allocation": allocations[job.job_id]})
            if job.job_id in allocations
            else job
            for job in built.billing_jobs
        ]
    if measurements:
        updates["measurements"] = measurements
    return built.model_copy(update=updates) if updates else built


def _details_block(sticky: str, title_prefix: str) -> str:
    """The one fold with this title, whole, with every fold inside it."""
    # Tags inside code are text. Blank them at the same length, so offsets still hold.
    plain = re.sub(r"(`+)(?!`).*?(?<!`)\1(?!`)", lambda match: " " * len(match[0]), sticky)
    starts = [match.start() for match in re.finditer(r"<details>\n<summary>", plain)
              if f"<strong>{title_prefix}" in sticky[match.start():sticky.index("</summary>", match.start())]]
    assert len(starts) == 1, f"Expected exactly 1 details block for {title_prefix!r}, found {len(starts)}"
    depth = 0
    for tag in re.finditer(r"<(/?)details>", plain[starts[0]:]):
        depth += -1 if tag[1] else 1
        if depth == 0:
            return sticky[starts[0]:starts[0] + tag.end()]
    raise AssertionError(f"{title_prefix!r} is never closed")


def build_sanitized_example_reports() -> dict[str, object]:
    """Sanitized public example reports for realistic sticky rendering and screenshot capture."""
    pytest_job = _make_job(10, "Pytest", seconds=60.0)
    typecheck_job = _make_job(11, "Type check", seconds=45.0)
    shard_pool = ShardPoolMeasurement(
        run_id=RUN_ID,
        run_attempt=RUN_ATTEMPT,
        head_sha=HEAD_SHA,
        pool="pytest:1-3",
        configured_shards=3,
        cpu_count=EIGHT_CORES,
        shards=[
            ShardInterval(index=1, start_seconds=0.0, end_seconds=28.7, exit_code=0),
            ShardInterval(index=2, start_seconds=0.0, end_seconds=30.1, exit_code=0),
            ShardInterval(index=3, start_seconds=0.0, end_seconds=31.0, exit_code=0),
        ],
    )
    sizing = RunnerSizingEvidenceV1(
        phases=[
            PhaseCpuSummaryV1(
                job_id=10,
                job_name="Pytest",
                phase="setup",
                pool="jog-8vcpu",
                reserved_cores=EIGHT_CORES,
                avg_cores=4.1,
                peak_cores=7.9,
                covered_seconds=20.0,
                occupied_seconds=20.0,
            ),
            PhaseCpuSummaryV1(
                job_id=10,
                job_name="Pytest",
                phase="execution",
                subject="Tests",
                pool="jog-8vcpu",
                reserved_cores=EIGHT_CORES,
                avg_cores=3.2,
                peak_cores=4.0,
                covered_seconds=40.0,
                occupied_seconds=40.0,
            ),
            PhaseCpuSummaryV1(
                job_id=11,
                job_name="Type check",
                pool="jog-8vcpu",
                reserved_cores=EIGHT_CORES,
                avg_cores=6.1,
                peak_cores=7.7,
                covered_seconds=45.0,
                occupied_seconds=45.0,
            ),
        ],
        opportunities=[
            SizingOpportunityV1(
                job_id=10,
                job_name="Pytest",
                current_pool="jog-8vcpu",
                recommended_pool="jog-4vcpu",
                estimated_net_gain_pct=Decimal("24.5"),
                supported_cost_saving_pct=Decimal("24.5"),
                basis=SavingsBasis.MODELED,
            )
        ],
    )
    realistic = _make_report(
        [pytest_job, typecheck_job],
        allocations={
            10: RunnerCpuAllocation(
                pool="jog-8vcpu",
                cores=EIGHT_CORES,
                occupied_seconds=60.0,
                covered_seconds=60.0,
                used_core_seconds=210.0,
                peak_sampled_cores=7.9,
            ),
            11: RunnerCpuAllocation(
                pool="jog-8vcpu",
                cores=EIGHT_CORES,
                occupied_seconds=45.0,
                covered_seconds=45.0,
                used_core_seconds=274.5,
                peak_sampled_cores=7.7,
            ),
        },
        measurements=[shard_pool],
        extensions={RUNNER_SIZING_EXTENSION: sizing.model_dump(mode="json")},
        gate_job="Pytest",
    )
    equal_time_sizing = RunnerSizingEvidenceV1(
        phases=[
            PhaseCpuSummaryV1(
                job_id=12,
                job_name="Build container",
                pool="jog-8vcpu",
                reserved_cores=EIGHT_CORES,
                avg_cores=2.4,
                peak_cores=3.8,
                covered_seconds=90.0,
                occupied_seconds=90.0,
            )
        ],
        opportunities=[
            SizingOpportunityV1(
                job_id=12,
                job_name="Build container",
                current_pool="jog-8vcpu",
                recommended_pool="jog-4vcpu",
                estimated_net_gain_pct=EXPECTED_8_TO_4_SAVING_PCT,
                supported_cost_saving_pct=EXPECTED_8_TO_4_SAVING_PCT,
                basis=SavingsBasis.EQUAL_TIME_PRICE,
            )
        ],
    )
    equal_time = _make_report(
        [_make_job(12, "Build container", seconds=90.0)],
        allocations={
            12: RunnerCpuAllocation(
                pool="jog-8vcpu",
                cores=EIGHT_CORES,
                occupied_seconds=90.0,
                covered_seconds=90.0,
                used_core_seconds=216.0,
                peak_sampled_cores=3.8,
            )
        },
        extensions={RUNNER_SIZING_EXTENSION: equal_time_sizing.model_dump(mode="json")},
        gate_job="Build container",
    )
    no_telemetry = _make_report(
        [_make_job(13, "Compile", seconds=40.0)],
        allocations={13: RunnerCpuAllocation(pool="jog-8vcpu", cores=EIGHT_CORES, occupied_seconds=40.0)},
        gate_job="Compile",
    )
    return {
        "realistic": realistic,
        "equal_time_8_to_4": equal_time,
        "no_telemetry": no_telemetry,
    }


def render_sanitized_examples() -> dict[str, str]:
    """Render each sanitized example report through production ``render_markdown``."""
    return {name: render_markdown(item) for name, item in build_sanitized_example_reports().items()}


def test_realistic_sticky_renders_approved_efficiency_sections_and_keeps_other_sections_unchanged() -> None:
    sticky = render_sanitized_examples()["realistic"]

    # The board answers first; the evidence stays closed below it.
    assert "<details open" not in sticky
    assert "Passed in 1m</h3>" in sticky
    assert "<strong>What else avoided work?</strong>" in sticky
    assert "Sharding &amp; runner efficiency" not in sticky
    assert "Runner CPU allocation" not in sticky

    # Shard balance and Runner sizing stay together inside the Runners fold.
    assert (
        sticky.index("<summary>Checks")
        < sticky.index("<summary>Test plan")
        < sticky.index("<strong>What else avoided work?</strong>")
        < sticky.index("<summary>Runners")
        < sticky.index("<strong>Shard balance")
        < sticky.index("<strong>Runner sizing")
    )
    # Shard balance section matches approved summary and retains shard evidence.
    shard_section = _details_block(sticky, "Shard balance")
    assert "<strong>Shard balance · 🟢 Even finish</strong>" in shard_section
    assert "3 shards on 8 CPUs · 31s elapsed · 2.3s between first and last finish" in shard_section
    assert "| Pool | Shards | CPUs | Elapsed | Finish spread | Slot occupancy | Idle slot-time | Tail / median |" in shard_section
    assert "| `pytest:1-3` / 1 | 0.00s | 28.70s | 28.70s | 0 |" in shard_section
    assert "Rebalancing" not in shard_section

    # Runner sizing section matches approved summary and compact phase table without double reporting.
    sizing_section = _details_block(sticky, "Runner sizing")
    assert "<strong>Runner sizing · 🟡 Pytest · up to 24% lower cost</strong>" in sizing_section
    assert "Tests averaged 3.2 of 8 CPUs · setup peaked at 7.9" in sizing_section
    assert "| Job phase | Avg / reserved | Peak | Finding |" in sizing_section
    assert "| Pytest setup | 4.1 / 8 | 7.9 | Peak near limit |" in sizing_section
    assert "| Pytest execution | 3.2 / 8 | 4.0 | up to 24% lower cost (jog-8vcpu → jog-4vcpu, est. after overhead) |" in sizing_section
    assert "| Type check | 6.1 / 8 | 7.7 | Well-utilized |" in sizing_section
    # Pytest is represented once via its phases, not duplicated as a whole-job row.
    assert "| Pytest |" not in sizing_section
    assert sizing_section.count("| Type check |") == 1


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (Decimal("9.99"), False),
        (Decimal("9.9999"), False),
        (Decimal("10"), True),
        (Decimal("10.00"), True),
        (Decimal("10.01"), True),
        (9.99, False),
        (10.0, True),
        (10.01, True),
        (None, False),
        (float("nan"), False),
        (float("inf"), False),
        (Decimal("-1"), False),
    ],
)
def test_opportunity_threshold_invariant_is_inclusive_unrounded_at_10_percent(value, expected: bool) -> None:
    """INVARIANT: P=10% threshold uses unrounded values and is inclusive (>=10%)."""
    assert meets_opportunity_threshold(value) is expected


@pytest.mark.parametrize(
    ("pct", "expected_opportunity"),
    [
        (Decimal("9.99"), False),
        (Decimal("10"), True),
        (Decimal("10.01"), True),
    ],
    ids=["below-9.99", "exact-10", "above-10.01"],
)
def test_runner_sizing_enforces_p10_gate_in_both_summary_and_expanded_table(
    pct: Decimal,
    expected_opportunity: bool,
) -> None:
    job = _make_job(20, "Pytest", seconds=100.0)
    sizing = RunnerSizingEvidenceV1(
        phases=[
            PhaseCpuSummaryV1(
                job_id=20,
                job_name="Pytest",
                phase="execution",
                pool="jog-8vcpu",
                reserved_cores=EIGHT_CORES,
                avg_cores=3.2,
                peak_cores=4.0,
            )
        ],
        opportunities=[
            SizingOpportunityV1(
                job_id=20,
                job_name="Pytest",
                current_pool="jog-8vcpu",
                recommended_pool="jog-4vcpu",
                estimated_net_gain_pct=pct,
                supported_cost_saving_pct=pct,
                basis=SavingsBasis.MODELED,
            )
        ],
    )
    report = _make_report([job], extensions={RUNNER_SIZING_EXTENSION: sizing.model_dump(mode="json")})
    section = _details_block(render_markdown(report), "Runner sizing")

    if expected_opportunity:
        assert "<strong>Runner sizing · 🟡 Pytest · up to 10% lower cost</strong>" in section
        assert "up to 10% lower cost" in section.split("</summary>", 1)[1]
    else:
        assert "<strong>Runner sizing · ⚪ Measured</strong>" in section
        assert "🟡" not in section
        assert "lower cost" not in section
        assert "up to " not in section
        assert "| Pytest execution | 3.2 / 8 | 4.0 | Measured |" in section


@pytest.mark.parametrize(
    ("short_shard_end", "expected_opportunity"),
    [
        # 100s job = 50s overhead + 50s shard pool:
        # [50.0, 30.02] -> ideal 40.01 -> saving 9.99s -> 9.99% of job time (< 10%)
        (30.02, False),
        # [50.0, 30.00] -> ideal 40.00 -> saving 10.00s -> 10.00% of job time (== 10%)
        (30.00, True),
        # [50.0, 29.98] -> ideal 39.99 -> saving 10.01s -> 10.01% of job time (> 10%)
        (29.98, True),
    ],
    ids=["below-9.99", "exact-10", "above-10.01"],
)
def test_shard_balance_enforces_p10_gate_after_job_overhead(
    short_shard_end: float,
    expected_opportunity: bool,
) -> None:
    job = _make_job(30, "Pytest", seconds=100.0)
    pool = ShardPoolMeasurement(
        run_id=RUN_ID,
        run_attempt=RUN_ATTEMPT,
        head_sha=HEAD_SHA,
        pool="pytest:1-2",
        configured_shards=2,
        cpu_count=EIGHT_CORES,
        shards=[
            ShardInterval(index=1, start_seconds=0.0, end_seconds=50.0, exit_code=0),
            ShardInterval(index=2, start_seconds=0.0, end_seconds=short_shard_end, exit_code=0),
        ],
    )
    section = _details_block(render_markdown(_make_report([job], measurements=[pool])), "Shard balance")

    if expected_opportunity:
        assert "<strong>Shard balance · 🟡 Uneven finish · up to 10% faster</strong>" in section
        assert "Rebalancing `pytest:1-2` could save up to 10% of job time" in section
    else:
        assert "<strong>Shard balance · ⚪ Finish times</strong>" in section
        assert "🟡" not in section
        assert "Rebalancing" not in section
        assert "up to " not in section


def test_overhead_prevents_pool_only_imbalance_from_triggering_job_opportunity() -> None:
    # 50s vs 30s is 20% of the 50s pool, but only 5% of a 200s job (150s overhead).
    job = _make_job(31, "Pytest", seconds=200.0)
    pool = ShardPoolMeasurement(
        run_id=RUN_ID,
        run_attempt=RUN_ATTEMPT,
        head_sha=HEAD_SHA,
        pool="pytest:1-2",
        configured_shards=2,
        cpu_count=EIGHT_CORES,
        shards=[
            ShardInterval(index=1, start_seconds=0.0, end_seconds=50.0, exit_code=0),
            ShardInterval(index=2, start_seconds=0.0, end_seconds=30.0, exit_code=0),
        ],
    )
    section = _details_block(render_markdown(_make_report([job], measurements=[pool])), "Shard balance")
    assert "<strong>Shard balance · ⚪ Finish times</strong>" in section
    assert "Rebalancing" not in section


def test_sixty_percent_spare_cpu_is_not_sixty_percent_cost_savings_and_8_to_4_is_labeled_equal_time() -> None:
    assert equal_time_price_saving_pct(JOG_8_RATE, JOG_4_RATE) == EXPECTED_8_TO_4_SAVING_PCT
    assert equal_time_price_saving_pct(GH_8_RATE, GH_4_RATE) == EXPECTED_8_TO_4_SAVING_PCT
    assert round(EXPECTED_8_TO_4_SAVING_PCT, 2) == Decimal("45.45")

    # Generic fallback without a sizing-owner opportunity stays purely factual (no local sizing engine).
    low_cpu_job = _make_job(40, "Pytest", seconds=60.0)
    factual_fallback = _make_report(
        [low_cpu_job],
        allocations={
            40: RunnerCpuAllocation(
                pool="jog-8vcpu",
                cores=EIGHT_CORES,
                occupied_seconds=60.0,
                covered_seconds=60.0,
                used_core_seconds=192.0,  # 3.2 avg cores = 60% spare
                peak_sampled_cores=3.8,
            )
        },
    )
    fallback_section = _details_block(render_markdown(factual_fallback), "Runner sizing")
    assert "<strong>Runner sizing · ⚪ Measured</strong>" in fallback_section
    assert "| Pytest | 3.2 / 8 | 3.8 | Measured |" in fallback_section
    assert "Healthy" not in fallback_section
    assert "60%" not in fallback_section
    assert "lower cost" not in fallback_section
    assert "🟡" not in fallback_section

    # Equal-time 8 -> 4 scenario supplied by sizing owner saves 45.45% (not 60%) and is explicitly labeled.
    equal_time_sizing = RunnerSizingEvidenceV1(
        phases=[
            PhaseCpuSummaryV1(
                job_id=40,
                job_name="Pytest",
                pool="jog-8vcpu",
                reserved_cores=EIGHT_CORES,
                avg_cores=3.2,
                peak_cores=3.8,
                covered_seconds=60.0,
                occupied_seconds=60.0,
            )
        ],
        opportunities=[
            SizingOpportunityV1(
                job_id=40,
                job_name="Pytest",
                current_pool="jog-8vcpu",
                recommended_pool="jog-4vcpu",
                estimated_net_gain_pct=EXPECTED_8_TO_4_SAVING_PCT,
                supported_cost_saving_pct=EXPECTED_8_TO_4_SAVING_PCT,
                basis=SavingsBasis.EQUAL_TIME_PRICE,
            )
        ],
    )
    equal_time_report = _make_report(
        [low_cpu_job],
        extensions={RUNNER_SIZING_EXTENSION: equal_time_sizing.model_dump(mode="json")},
    )
    fitting_section = _details_block(render_markdown(equal_time_report), "Runner sizing")
    assert "<strong>Runner sizing · 🟡 Pytest · up to 45% lower cost (equal-time)</strong>" in fitting_section
    assert "equal-time price scenario" in fitting_section
    assert "Equal-time price scenarios compare list rates at unchanged runtime" in fitting_section
    assert "60%" not in fitting_section


def test_disagreeing_job_ids_and_matrix_entries_never_cross_match_by_name() -> None:
    matrix_a = _make_job(41, "Build", seconds=120.0, conclusion="failure")
    matrix_b = _make_job(42, "Build", seconds=120.0, conclusion="success")
    sizing = RunnerSizingEvidenceV1(
        phases=[
            PhaseCpuSummaryV1(
                job_id=41,
                job_name="Build",
                phase="compile",
                pool="jog-8vcpu",
                reserved_cores=EIGHT_CORES,
                avg_cores=2.0,
                peak_cores=3.0,
            ),
            PhaseCpuSummaryV1(
                job_id=42,
                job_name="Build",
                phase="compile",
                pool="jog-8vcpu",
                reserved_cores=EIGHT_CORES,
                avg_cores=2.5,
                peak_cores=3.5,
            ),
        ],
        opportunities=[
            SizingOpportunityV1(
                job_id=42,
                job_name="Build",
                current_pool="jog-8vcpu",
                recommended_pool="jog-4vcpu",
                estimated_net_gain_pct=Decimal("25"),
                supported_cost_saving_pct=Decimal("25"),
                basis=SavingsBasis.MODELED,
            ),
        ],
    )
    section = _details_block(
        render_markdown(
            _make_report(
                [matrix_a, matrix_b],
                extensions={RUNNER_SIZING_EXTENSION: sizing.model_dump(mode="json")},
            )
        ),
        "Runner sizing",
    )
    # Job 41 failed and must NOT receive job 42's opportunity; job 42 succeeded and must NOT inherit job 41's failure.
    assert "| Build compile | 2.0 / 8 | 3.0 | Job failed (sizing withheld) |" in section
    assert "| Build compile | 2.5 / 8 | 3.5 | up to 25% lower cost (jog-8vcpu → jog-4vcpu, est. after overhead) |" in section
    assert "<strong>Runner sizing · 🟡 Build · up to 25% lower cost</strong>" in section

    # A second matrix job with billing_jobs allocation is NOT hidden by a seam phase covering a different job_id.
    only_a_seam = RunnerSizingEvidenceV1(phases=[sizing.phases[0]])
    partial_section = _details_block(
        render_markdown(
            _make_report(
                [matrix_a, matrix_b],
                allocations={
                    41: RunnerCpuAllocation(pool="jog-8vcpu", cores=EIGHT_CORES, occupied_seconds=120.0, covered_seconds=120.0, used_core_seconds=240.0, peak_sampled_cores=3.0),
                    42: RunnerCpuAllocation(pool="jog-8vcpu", cores=EIGHT_CORES, occupied_seconds=120.0, covered_seconds=120.0, used_core_seconds=720.0, peak_sampled_cores=7.4),
                },
                extensions={RUNNER_SIZING_EXTENSION: only_a_seam.model_dump(mode="json")},
            )
        ),
        "Runner sizing",
    )
    assert "| Build compile | 2.0 / 8 | 3.0 | Job failed (sizing withheld) |" in partial_section
    assert "| Build | 6.0 / 8 | 7.4 | Well-utilized |" in partial_section


def test_supported_opportunity_without_cost_pct_uses_concise_measurement_in_title() -> None:
    job = _make_job(43, "Pytest", seconds=60.0, labels=["custom-8"], runner_name="self-hosted-1")
    sizing = RunnerSizingEvidenceV1(
        phases=[
            PhaseCpuSummaryV1(
                job_id=43,
                job_name="Pytest",
                phase="execution",
                pool="custom-8",
                reserved_cores=EIGHT_CORES,
                avg_cores=3.2,
                peak_cores=4.0,
            )
        ],
        opportunities=[
            SizingOpportunityV1(
                job_id=43,
                job_name="Pytest",
                estimated_net_gain_pct=Decimal("18"),
                supported_cost_saving_pct=None,
                basis=SavingsBasis.MODELED,
            )
        ],
    )
    section = _details_block(
        render_markdown(_make_report([job], extensions={RUNNER_SIZING_EXTENSION: sizing.model_dump(mode="json")})),
        "Runner sizing",
    )
    assert "<strong>Runner sizing · 🟡 Pytest · 3.2 / 8 avg CPUs</strong>" in section
    assert "lower cost" not in section


def test_no_telemetry_sparse_coverage_and_corrupted_seam_stay_unobtrusive() -> None:
    # No CPU allocation and no shards -> both efficiency sections omitted.
    bare_sticky = render_markdown(_make_report([_make_job(50, "Lint")]))
    assert "Runner sizing" not in bare_sticky
    assert "Shard balance" not in bare_sticky

    # Reservations with zero CPU samples -> unobtrusive unknown telemetry, no false precision or savings.
    job = _make_job(51, "Tests", seconds=60.0)
    no_samples = _make_report(
        [job],
        allocations={51: RunnerCpuAllocation(pool="jog-8vcpu", cores=EIGHT_CORES, occupied_seconds=60.0)},
        extensions={RUNNER_SIZING_EXTENSION: {"schema_version": "invalid"}},
    )
    no_samples_section = _details_block(render_markdown(no_samples), "Runner sizing")
    assert "<strong>Runner sizing · ⚪ No CPU telemetry</strong>" in no_samples_section
    assert "| Tests | unknown / 8 | unknown | CPU usage unknown |" in no_samples_section
    assert "lower cost" not in no_samples_section

    # Sparse coverage (<50%), missing peak, or bursty setup peaking near limit withholds equal-time advice
    # and never labels sparse/partial evidence as "Healthy".
    for covered, peak, expected_finding in (
        (10.0, 2.0, "Sparse samples (17% coverage)"),
        (60.0, None, "Partial CPU data"),
    ):
        sparse_seam = RunnerSizingEvidenceV1(
            phases=[
                PhaseCpuSummaryV1(
                    job_id=51,
                    job_name="Tests",
                    pool="jog-8vcpu",
                    reserved_cores=EIGHT_CORES,
                    avg_cores=2.0,
                    peak_cores=peak,
                    covered_seconds=covered,
                    occupied_seconds=60.0,
                )
            ],
            opportunities=[
                SizingOpportunityV1(
                    job_id=51,
                    job_name="Tests",
                    current_pool="jog-8vcpu",
                    recommended_pool="jog-4vcpu",
                    estimated_net_gain_pct=EXPECTED_8_TO_4_SAVING_PCT,
                    supported_cost_saving_pct=EXPECTED_8_TO_4_SAVING_PCT,
                    basis=SavingsBasis.EQUAL_TIME_PRICE,
                )
            ],
        )
        sparse = _make_report(
            [job],
            extensions={RUNNER_SIZING_EXTENSION: sparse_seam.model_dump(mode="json")},
        )
        sparse_section = _details_block(render_markdown(sparse), "Runner sizing")
        assert "🟡" not in sparse_section
        assert "lower cost" not in sparse_section
        assert "Healthy" not in sparse_section
        assert expected_finding in sparse_section

    # Equal-time scenario is also withheld when a setup phase peaks near ceiling (7.9 / 8).
    bursty_setup_seam = RunnerSizingEvidenceV1(
        phases=[
            PhaseCpuSummaryV1(
                job_id=51,
                job_name="Tests",
                phase="setup",
                pool="jog-8vcpu",
                reserved_cores=EIGHT_CORES,
                avg_cores=4.1,
                peak_cores=7.9,
                covered_seconds=20.0,
                occupied_seconds=20.0,
            ),
            PhaseCpuSummaryV1(
                job_id=51,
                job_name="Tests",
                phase="execution",
                pool="jog-8vcpu",
                reserved_cores=EIGHT_CORES,
                avg_cores=3.2,
                peak_cores=4.0,
                covered_seconds=40.0,
                occupied_seconds=40.0,
            ),
        ],
        opportunities=[
            SizingOpportunityV1(
                job_id=51,
                job_name="Tests",
                current_pool="jog-8vcpu",
                recommended_pool="jog-4vcpu",
                estimated_net_gain_pct=EXPECTED_8_TO_4_SAVING_PCT,
                supported_cost_saving_pct=EXPECTED_8_TO_4_SAVING_PCT,
                basis=SavingsBasis.EQUAL_TIME_PRICE,
            )
        ],
    )
    bursty_section = _details_block(
        render_markdown(_make_report([job], extensions={RUNNER_SIZING_EXTENSION: bursty_setup_seam.model_dump(mode="json")})),
        "Runner sizing",
    )
    assert "🟡" not in bursty_section
    assert "lower cost" not in bursty_section

    # Unmeasured coverage stays unknown (never reported as 100% coverage).
    no_cov_seam = RunnerSizingEvidenceV1(
        phases=[
            PhaseCpuSummaryV1(
                job_id=51,
                job_name="Tests",
                pool="jog-8vcpu",
                reserved_cores=EIGHT_CORES,
                avg_cores=6.0,
                peak_cores=7.5,
            )
        ]
    )
    no_cov_section = _details_block(
        render_markdown(_make_report([job], extensions={RUNNER_SIZING_EXTENSION: no_cov_seam.model_dump(mode="json")})),
        "Runner sizing",
    )
    assert "CPU sample coverage" not in no_cov_section

    # Partial shard pool (only 2 of 4 configured shards recorded) suppresses balance claims.
    partial_pool = ShardPoolMeasurement(
        run_id=RUN_ID,
        run_attempt=RUN_ATTEMPT,
        head_sha=HEAD_SHA,
        pool="tests:1-4",
        configured_shards=4,
        cpu_count=EIGHT_CORES,
        shards=[
            ShardInterval(index=1, start_seconds=0.0, end_seconds=50.0, exit_code=0),
            ShardInterval(index=2, start_seconds=0.0, end_seconds=10.0, exit_code=0),
        ],
    )
    partial_shards = _details_block(render_markdown(_make_report([job], measurements=[partial_pool])), "Shard balance")
    assert "<strong>Shard balance · ⚪ Partial shard data</strong>" in partial_shards
    assert "2 of 4 shards recorded on 8 CPUs · 50s elapsed" in partial_shards
    assert "Rebalancing" not in partial_shards


def test_failures_and_oom_kills_withhold_opportunities_across_both_sections() -> None:
    failed_job = _make_job(60, "Pytest", seconds=60.0, conclusion="failure")
    failed_pool = ShardPoolMeasurement(
        run_id=RUN_ID,
        run_attempt=RUN_ATTEMPT,
        head_sha=HEAD_SHA,
        pool="pytest:1-2",
        configured_shards=2,
        cpu_count=EIGHT_CORES,
        shards=[
            ShardInterval(index=1, start_seconds=0.0, end_seconds=55.0, exit_code=0),
            ShardInterval(index=2, start_seconds=0.0, end_seconds=3.0, exit_code=1),
        ],
    )
    # Even if a seam passes a 40% opportunity on a failed job, presentation must withhold it.
    seam = RunnerSizingEvidenceV1(
        phases=[
            PhaseCpuSummaryV1(
                job_id=60,
                job_name="Pytest",
                pool="jog-8vcpu",
                reserved_cores=EIGHT_CORES,
                avg_cores=2.0,
                peak_cores=3.0,
            )
        ],
        opportunities=[
            SizingOpportunityV1(
                job_id=60,
                job_name="Pytest",
                current_pool="jog-8vcpu",
                recommended_pool="jog-4vcpu",
                estimated_net_gain_pct=Decimal("40"),
                supported_cost_saving_pct=Decimal("40"),
            )
        ],
    )
    failed_sticky = render_markdown(
        _make_report(
            [failed_job],
            measurements=[failed_pool],
            extensions={RUNNER_SIZING_EXTENSION: seam.model_dump(mode="json")},
        )
    )
    shard_section = _details_block(failed_sticky, "Shard balance")
    assert "<strong>Shard balance · 🔴 1 shard failed</strong>" in shard_section
    assert "Rebalancing" not in shard_section

    sizing_section = _details_block(failed_sticky, "Runner sizing")
    assert "<strong>Runner sizing · ⚪ Failed run</strong>" in sizing_section
    assert "Job failed (sizing withheld)" in sizing_section
    assert "lower cost" not in sizing_section

    # OOM kill in JogEvidence suppresses downsizing even on a green job with low CPU.
    oom_job = _make_job(61, "Pytest", seconds=60.0, conclusion="success")
    jog_evidence = JogEvidence(
        jobs={
            61: JogJobTelemetryV1(
                size="jog-8vcpu",
                billed_seconds=60.0,
                billed_cost_usd=Decimal("0.004400"),
                covered_seconds=60.0,
                used_core_seconds=120.0,
                peak_cores=3.0,
                memory_kills=1,
            )
        }
    )
    oom_sticky = render_markdown(
        _make_report(
            [oom_job],
            allocations={
                61: RunnerCpuAllocation(
                    pool="jog-8vcpu",
                    cores=EIGHT_CORES,
                    occupied_seconds=60.0,
                    covered_seconds=60.0,
                    used_core_seconds=120.0,
                    peak_sampled_cores=3.0,
                )
            },
            extensions={PROVIDER_EXTENSION: {"jog": jog_evidence.model_dump(mode="json")}},
        )
    )
    oom_sizing = _details_block(oom_sticky, "Runner sizing")
    assert "<strong>Runner sizing · 🔴 OOM observed</strong>" in oom_sizing
    assert "1 OOM kill (sizing withheld)" in oom_sizing
    assert "lower cost" not in oom_sizing
    # Provider telemetry section remains intact without duplicated memory/disk/network tables in Runner sizing.
    assert "Jog runner telemetry" in oom_sticky
    assert "Disk peak" not in oom_sizing


def test_multi_pools_and_multi_attempts_prevent_double_reporting() -> None:
    attempt1_job = _make_job(70, "Pytest", seconds=60.0, attempt=1, conclusion="failure")
    attempt2_pytest = _make_job(71, "Pytest", seconds=60.0, attempt=2, conclusion="success")
    attempt2_lint = _make_job(72, "Lint", seconds=30.0, labels=["jog-4vcpu"], attempt=2, conclusion="success")

    pool_a = ShardPoolMeasurement(
        run_id=RUN_ID,
        run_attempt=2,
        head_sha=HEAD_SHA,
        pool="unit:1-2",
        configured_shards=2,
        cpu_count=EIGHT_CORES,
        shards=[
            ShardInterval(index=1, start_seconds=0.0, end_seconds=20.0, exit_code=0),
            ShardInterval(index=2, start_seconds=0.0, end_seconds=19.0, exit_code=0),
        ],
    )
    pool_b = ShardPoolMeasurement(
        run_id=RUN_ID,
        run_attempt=2,
        head_sha=HEAD_SHA,
        pool="integration:1-2",
        configured_shards=2,
        cpu_count=FOUR_CORES,
        shards=[
            ShardInterval(index=1, start_seconds=0.0, end_seconds=30.0, exit_code=0),
            ShardInterval(index=2, start_seconds=0.0, end_seconds=28.0, exit_code=0),
        ],
    )
    sticky = render_markdown(
        _make_report(
            [attempt2_pytest, attempt2_lint],
            billing_jobs=[attempt1_job, attempt2_pytest, attempt2_lint],
            run_attempt=2,
            allocations={
                70: RunnerCpuAllocation(
                    pool="jog-8vcpu",
                    cores=EIGHT_CORES,
                    occupied_seconds=60.0,
                    covered_seconds=60.0,
                    used_core_seconds=90.0,
                    peak_sampled_cores=2.0,
                ),
                71: RunnerCpuAllocation(
                    pool="jog-8vcpu",
                    cores=EIGHT_CORES,
                    occupied_seconds=60.0,
                    covered_seconds=60.0,
                    used_core_seconds=360.0,
                    peak_sampled_cores=7.6,
                ),
                72: RunnerCpuAllocation(
                    pool="jog-4vcpu",
                    cores=FOUR_CORES,
                    occupied_seconds=30.0,
                    covered_seconds=30.0,
                    used_core_seconds=90.0,
                    peak_sampled_cores=3.5,
                ),
            },
            measurements=[pool_a, pool_b],
        )
    )

    sizing_section = _details_block(sticky, "Runner sizing")
    assert "<strong>Runner sizing · 🟢 Well-utilized</strong>" in sizing_section
    assert sizing_section.count("| Pytest |") == 1
    assert "| Pytest | 6.0 / 8 | 7.6 | Well-utilized |" in sizing_section
    assert "| Lint | 3.0 / 4 | 3.5 | Well-utilized |" in sizing_section
    assert "Pools: `jog-4vcpu` (4 CPUs), `jog-8vcpu` (8 CPUs)" in sizing_section
    assert "Earlier attempts excluded from sizing summary: `Pytest` (attempt 1, 1.5 / 8 avg)." in sizing_section

    # Shard balance section matches approved summary and retains shard evidence.
    shard_section = _details_block(sticky, "Shard balance")
    assert "<strong>Shard balance · 🟢 Even finish</strong>" in shard_section
    assert "4 shards across 2 pools · longest pool 30s · up to 2s between first and last finish" in shard_section
    assert "Overall occupancy unavailable (incomplete or overlapping pools)." in shard_section
    assert "Pool clocks are independent" in shard_section


def test_hostile_names_cannot_escape_closed_details_or_tables() -> None:
    hostile = "bad|name</summary></details><details open><summary>x"
    job = _make_job(80, hostile, seconds=60.0)
    pool = ShardPoolMeasurement(
        run_id=RUN_ID,
        run_attempt=RUN_ATTEMPT,
        head_sha=HEAD_SHA,
        pool=hostile,
        configured_shards=1,
        cpu_count=FOUR_CORES,
        shards=[ShardInterval(index=1, start_seconds=0.0, end_seconds=12.0, exit_code=0)],
    )
    sticky = render_markdown(
        _make_report(
            [job],
            allocations={
                80: RunnerCpuAllocation(
                    pool="jog-8vcpu",
                    cores=EIGHT_CORES,
                    occupied_seconds=60.0,
                    covered_seconds=60.0,
                    used_core_seconds=300.0,
                    peak_sampled_cores=7.2,
                )
            },
            measurements=[pool],
        )
    )
    sizing_section = _details_block(sticky, "Runner sizing")
    # Shard balance section matches approved summary and retains shard evidence.
    shard_section = _details_block(sticky, "Shard balance")
    for section in (sizing_section, shard_section):
        outside_code = re.sub(r"`[^`]*`", "", section)
        assert "<details open>" not in outside_code
        assert outside_code.count("<details>") == outside_code.count("</details>") == 1
        assert outside_code.count("<summary>") == outside_code.count("</summary>") == 1
    assert r"bad\|name" in sizing_section
    assert "&lt;details open&gt;" in sizing_section


def test_arbitrary_non_test_jobs_retain_literal_step_names_without_name_based_advice() -> None:
    docker_job = _make_job(90, "Docker build", seconds=80.0, labels=["custom-8"], runner_name="worker-9")
    sizing = RunnerSizingEvidenceV1(
        phases=[
            PhaseCpuSummaryV1(
                job_id=90,
                job_name="Docker build",
                phase="setup",
                pool="custom-8",
                reserved_cores=EIGHT_CORES,
                avg_cores=3.5,
                peak_cores=7.1,
            ),
            PhaseCpuSummaryV1(
                job_id=90,
                job_name="Docker build",
                phase="execution",
                pool="custom-8",
                reserved_cores=EIGHT_CORES,
                avg_cores=1.2,
                peak_cores=2.0,
            ),
            PhaseCpuSummaryV1(
                job_id=90,
                job_name="Docker build",
                phase="Run cargo build --release",
                pool="custom-8",
                reserved_cores=EIGHT_CORES,
                avg_cores=4.0,
                peak_cores=6.0,
            ),
        ],
    )
    section = _details_block(
        render_markdown(
            _make_report(
                [docker_job],
                rates=[RunnerSkuRateV1(sku="custom", runner_label="custom-8", allocated_cores=EIGHT_CORES)],
                pricing_plugins=(),
                extensions={RUNNER_SIZING_EXTENSION: sizing.model_dump(mode="json")},
            )
        ),
        "Runner sizing",
    )
    # Regression: generic phase "execution" on a Docker build must NEVER be rewritten to "Tests".
    assert "Tests averaged" not in section
    assert "Docker build execution averaged 1.2 of 8 CPUs · setup peaked at 7.1" in section
    assert "| Docker build setup | 3.5 / 8 | 7.1 | Peak near limit |" in section
    assert "| Docker build execution | 1.2 / 8 | 2.0 | Measured |" in section
    assert "Healthy" not in section
    assert "| Docker build Run cargo build --release | 4.0 / 8 | 6.0 | Well-utilized |" in section
    assert "lower cost" not in section
    assert "🟡" not in section


def test_sanitized_examples_helper_renders_all_scenarios() -> None:
    rendered = render_sanitized_examples()
    assert set(rendered) == {"realistic", "equal_time_8_to_4", "no_telemetry"}
    assert "Runner sizing · 🟡 Build container · up to 45% lower cost (equal-time)" in rendered["equal_time_8_to_4"]
    assert "Runner sizing · ⚪ No CPU telemetry" in rendered["no_telemetry"]


def test_equal_time_opportunity_withheld_when_phase_evidence_or_coverage_is_absent() -> None:
    job = _make_job(95, "Pytest", seconds=60.0)
    # 1. Equal-time opportunity with unmeasured coverage (covered_seconds=None) must be withheld.
    unmeasured_cov = RunnerSizingEvidenceV1(
        phases=[
            PhaseCpuSummaryV1(
                job_id=95,
                job_name="Pytest",
                pool="jog-8vcpu",
                reserved_cores=EIGHT_CORES,
                avg_cores=2.0,
                peak_cores=3.0,
            )
        ],
        opportunities=[
            SizingOpportunityV1(
                job_id=95,
                job_name="Pytest",
                current_pool="jog-8vcpu",
                recommended_pool="jog-4vcpu",
                estimated_net_gain_pct=EXPECTED_8_TO_4_SAVING_PCT,
                supported_cost_saving_pct=EXPECTED_8_TO_4_SAVING_PCT,
                basis=SavingsBasis.EQUAL_TIME_PRICE,
            )
        ],
    )
    section = _details_block(
        render_markdown(_make_report([job], extensions={RUNNER_SIZING_EXTENSION: unmeasured_cov.model_dump(mode="json")})),
        "Runner sizing",
    )
    assert "🟡" not in section
    assert "lower cost" not in section

    # 2. Equal-time opportunity with NO matching phase rows (empty job_phases) must be withheld.
    other_job = _make_job(96, "Lint", seconds=30.0)
    orphan_equal_time = RunnerSizingEvidenceV1(
        phases=[
            PhaseCpuSummaryV1(
                job_id=96,
                job_name="Lint",
                pool="jog-8vcpu",
                reserved_cores=EIGHT_CORES,
                avg_cores=6.0,
                peak_cores=7.0,
                covered_seconds=30.0,
                occupied_seconds=30.0,
            )
        ],
        opportunities=[
            SizingOpportunityV1(
                job_id=95,
                job_name="Pytest",
                current_pool="jog-8vcpu",
                recommended_pool="jog-4vcpu",
                estimated_net_gain_pct=EXPECTED_8_TO_4_SAVING_PCT,
                supported_cost_saving_pct=EXPECTED_8_TO_4_SAVING_PCT,
                basis=SavingsBasis.EQUAL_TIME_PRICE,
            )
        ],
    )
    orphan_section = _details_block(
        render_markdown(
            _make_report([job, other_job], extensions={RUNNER_SIZING_EXTENSION: orphan_equal_time.model_dump(mode="json")})
        ),
        "Runner sizing",
    )
    assert "🟡" not in orphan_section
    assert "lower cost" not in orphan_section


def test_ambiguous_job_name_without_job_id_withholds_opportunity_on_matrix_failure() -> None:
    failed_matrix = _make_job(97, "Build", seconds=60.0, conclusion="failure")
    passed_matrix = _make_job(98, "Build", seconds=60.0, conclusion="success")
    seam = RunnerSizingEvidenceV1(
        phases=[
            PhaseCpuSummaryV1(
                job_id=97,
                job_name="Build",
                pool="jog-8vcpu",
                reserved_cores=EIGHT_CORES,
                avg_cores=2.0,
                peak_cores=3.0,
                covered_seconds=60.0,
                occupied_seconds=60.0,
            ),
            PhaseCpuSummaryV1(
                job_id=98,
                job_name="Build",
                pool="jog-8vcpu",
                reserved_cores=EIGHT_CORES,
                avg_cores=2.2,
                peak_cores=3.2,
                covered_seconds=60.0,
                occupied_seconds=60.0,
            ),
        ],
        opportunities=[
            # No job_id on an ambiguous matrix job name: must NOT bypass the failure guard.
            SizingOpportunityV1(
                job_id=None,
                job_name="Build",
                current_pool="jog-8vcpu",
                recommended_pool="jog-4vcpu",
                estimated_net_gain_pct=Decimal("30"),
                supported_cost_saving_pct=Decimal("30"),
                basis=SavingsBasis.MODELED,
            )
        ],
    )
    section = _details_block(
        render_markdown(
            _make_report(
                [failed_matrix, passed_matrix],
                extensions={RUNNER_SIZING_EXTENSION: seam.model_dump(mode="json")},
            )
        ),
        "Runner sizing",
    )
    assert "🟡" not in section
    assert "lower cost" not in section


def test_shard_balance_withholds_opportunity_when_job_wall_time_is_missing() -> None:
    # Even with a 50s vs 10s shard pool, missing job wall time means overhead is unknown.
    pool = ShardPoolMeasurement(
        run_id=RUN_ID,
        run_attempt=RUN_ATTEMPT,
        head_sha=HEAD_SHA,
        pool="pytest:1-2",
        configured_shards=2,
        cpu_count=EIGHT_CORES,
        shards=[
            ShardInterval(index=1, start_seconds=0.0, end_seconds=50.0, exit_code=0),
            ShardInterval(index=2, start_seconds=0.0, end_seconds=10.0, exit_code=0),
        ],
    )
    section = _details_block(render_markdown(_make_report([], measurements=[pool])), "Shard balance")
    assert "<strong>Shard balance · ⚪ Finish times</strong>" in section
    assert "Rebalancing" not in section
    assert "🟡" not in section

def test_late_start_is_not_a_distribution_problem() -> None:
    job = _make_job(12, "Build", seconds=50)
    pool = ShardPoolMeasurement(
        run_id=RUN_ID, run_attempt=RUN_ATTEMPT, head_sha=HEAD_SHA, pool="build:1-2", configured_shards=2,
        shards=[
            ShardInterval(index=1, start_seconds=0, end_seconds=20, exit_code=0),
            ShardInterval(index=2, start_seconds=25, end_seconds=45, exit_code=0),
        ],
    )
    section = _details_block(render_markdown(_make_report([job], measurements=[pool])), "Shard balance")
    assert "Staggered starts" in section
    assert "Rebalancing" not in section and "faster" not in section


def test_unrelated_only_job_is_not_evidence_of_the_pool_cost() -> None:
    job = _make_job(12, "Deploy", seconds=50)
    pool = ShardPoolMeasurement(
        run_id=RUN_ID, run_attempt=RUN_ATTEMPT, head_sha=HEAD_SHA, pool="unit:1-2", configured_shards=2,
        shards=[
            ShardInterval(index=1, start_seconds=0, end_seconds=20, exit_code=0),
            ShardInterval(index=2, start_seconds=0, end_seconds=45, exit_code=0),
        ],
    )
    section = _details_block(render_markdown(_make_report([job], measurements=[pool])), "Shard balance")
    assert "Even finish" not in section and "Rebalancing" not in section


def test_gate_name_cannot_end_snapshot_comment() -> None:
    from ci_esta.ci_observability.github import SNAPSHOT_PATTERN
    from ci_esta.ci_observability.report import sticky_snapshot

    name = "Build --> <details open>unexpected"
    report = _make_report([_make_job(12, name, seconds=50)], gate_job=name)
    match = SNAPSHOT_PATTERN.search(render_markdown(report))
    assert match and "-->" not in match["snapshot"]
    snapshot = sticky_snapshot(report)
    assert type(snapshot).model_validate_json(match["snapshot"]) == snapshot

@pytest.mark.parametrize("attempt", [1, 2])
def test_native_step_rows_require_matching_attempt_and_use_real_names(attempt: int) -> None:
    from ci_esta.ci_observability.providers.jog_api import JogStepResourcesV1

    job = _make_job(42, "Build").model_copy(update={"steps": [
        GitHubStepV1(number=1, name="Fetch sources", status="completed", conclusion="success",
                     started_at=BASE_TIME, completed_at=BASE_TIME + timedelta(seconds=10)),
        GitHubStepV1(number=2, name="Compile", status="completed", conclusion="success",
                     started_at=BASE_TIME + timedelta(seconds=10), completed_at=BASE_TIME + timedelta(seconds=60)),
    ]})
    observation = JogJobTelemetryV1(
        job_id=42, run_attempt=attempt, size="jog-8vcpu", billed_seconds=60, billed_cost_usd=Decimal("0.0044"),
        steps=[
            JogStepResourcesV1(step_number=1, measured_seconds=10, avg_cores=4, peak_cores=7.9),
            JogStepResourcesV1(step_number=2, measured_seconds=40, avg_cores=3, peak_cores=4),
        ],
    )
    report = _make_report(
        [job],
        allocations={42: RunnerCpuAllocation(pool="jog-8vcpu", cores=8, occupied_seconds=60, covered_seconds=50,
                                            used_core_seconds=160, peak_sampled_cores=7.9)},
        extensions={PROVIDER_EXTENSION: {"jog": JogEvidence(jobs={42: observation}).model_dump(mode="json")}},
    )
    section = _details_block(render_markdown(report), "Runner sizing")
    assert ("| Build Fetch sources | 4.0 / 8 | 7.9 |" in section) is (attempt == 1)
    assert ("| Build Compile | 3.0 / 8 | 4.0 |" in section) is (attempt == 1)
    assert "83% CPU sample coverage" in section
    assert "Tests averaged" not in section and "lower cost" not in section

    # A wrapper may run pytest. Only the matching VM can qualify the step or establish job overhead.
    pool = ShardPoolMeasurement(
        run_id=RUN_ID, run_attempt=RUN_ATTEMPT, head_sha=HEAD_SHA, pool="test:1-2", job="test",
        runner_name=job.runner_name, started_at=BASE_TIME + timedelta(seconds=12),
        completed_at=BASE_TIME + timedelta(seconds=57), configured_shards=2, activity=WorkloadActivity.PYTEST,
        shards=[
            ShardInterval(index=1, start_seconds=0, end_seconds=20, exit_code=0, pytest_seconds=15),
            ShardInterval(index=2, start_seconds=0, end_seconds=45, exit_code=0, pytest_seconds=40),
        ],
    )
    proven = render_markdown(report.model_copy(update={"measurements": [pool]}))
    assert ("Compile (includes pytest)" in proven) is (attempt == 1)
    assert "up to 20% faster" in _details_block(proven, "Shard balance")
    wrong_runner = pool.model_copy(update={"runner_name": "someone-else", "pool": "Build:1-2"})
    mismatch = render_markdown(report.model_copy(update={"measurements": [wrong_runner]}))
    assert "includes pytest" not in mismatch
    assert "faster" not in _details_block(mismatch, "Shard balance")
