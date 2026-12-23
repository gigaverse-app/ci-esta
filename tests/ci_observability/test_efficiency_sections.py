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
from ci_esta.measurements import ShardInterval, ShardPoolMeasurement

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


def _cpu(sticky: str) -> str:
    """The processor block of the Runners fold: one row per measured job, then its notes."""
    assert sticky.count("**Runner CPU utilization**") + sticky.count("Runner CPU:</strong>") == 1
    start = sticky.index("Runner CPU")
    return sticky[start:sticky.index("**Estimated runner cost", start)]


def _row(section: str, label: str) -> str:
    """The one row of this job or phase."""
    rows = [line for line in section.splitlines() if line.startswith(f"| **{label}**")]
    assert len(rows) == 1, section
    return rows[0]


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
def test_runner_sizing_enforces_p10_gate(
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
    section = _cpu(render_markdown(report))

    if expected_opportunity:
        assert "up to 10% lower cost (jog-8vcpu → jog-4vcpu, est. after overhead)" in _row(section, "Pytest · execution")
    else:
        assert "up to " not in section and "lower cost" not in section
        assert "**3.2 / 8 CPUs** (40%)" in _row(section, "Pytest · execution")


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
    fallback_section = _cpu(render_markdown(factual_fallback))
    assert "**3.2 / 8 CPUs** (40%)" in _row(fallback_section, "Pytest")
    assert "60%" not in fallback_section and "lower cost" not in fallback_section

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
    fitting_section = _cpu(render_markdown(equal_time_report))
    assert "up to 45% lower cost (jog-8vcpu → jog-4vcpu, equal-time price scenario)" in _row(fitting_section, "Pytest")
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
    section = _cpu(
        render_markdown(
            _make_report(
                [matrix_a, matrix_b],
                extensions={RUNNER_SIZING_EXTENSION: sizing.model_dump(mode="json")},
            )
        ))
    # Job 41 failed and must NOT receive job 42's opportunity; job 42 succeeded and must NOT inherit job 41's failure.
    failed, passed = [line for line in section.splitlines() if line.startswith("| **Build · compile**")]
    if "2.5 / 8" in failed:
        failed, passed = passed, failed
    assert "· failed" in failed and "2.0 / 8" in failed and "lower cost" not in failed
    assert "2.5 / 8" in passed and "up to 25% lower cost (jog-8vcpu → jog-4vcpu, est. after overhead)" in passed

    # A second matrix job with billing_jobs allocation is NOT hidden by a seam phase covering a different job_id.
    only_a_seam = RunnerSizingEvidenceV1(phases=[sizing.phases[0]])
    partial_section = _cpu(
        render_markdown(
            _make_report(
                [matrix_a, matrix_b],
                allocations={
                    41: RunnerCpuAllocation(pool="jog-8vcpu", cores=EIGHT_CORES, occupied_seconds=120.0, covered_seconds=120.0, used_core_seconds=240.0, peak_sampled_cores=3.0),
                    42: RunnerCpuAllocation(pool="jog-8vcpu", cores=EIGHT_CORES, occupied_seconds=120.0, covered_seconds=120.0, used_core_seconds=720.0, peak_sampled_cores=7.4),
                },
                extensions={RUNNER_SIZING_EXTENSION: only_a_seam.model_dump(mode="json")},
            )
        ))
    assert "· failed" in _row(partial_section, "Build · compile")
    assert "**6.0 / 8 CPUs**" in _row(partial_section, "Build")


def test_supported_opportunity_without_cost_pct_never_claims_a_lower_cost() -> None:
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
    section = _cpu(
        render_markdown(_make_report([job], extensions={RUNNER_SIZING_EXTENSION: sizing.model_dump(mode="json")})))
    assert "up to 18% net gain" in _row(section, "Pytest · execution")
    assert "lower cost" not in section


def test_no_telemetry_sparse_coverage_and_corrupted_seam_stay_unobtrusive() -> None:
    # No CPU allocation and no shards -> both efficiency sections omitted.
    bare_sticky = render_markdown(_make_report([_make_job(50, "Lint")]))
    assert "Runner CPU" not in bare_sticky
    assert "Shard pool" not in bare_sticky

    # Reservations with zero CPU samples -> unobtrusive unknown telemetry, no false precision or savings.
    job = _make_job(51, "Tests", seconds=60.0)
    no_samples = _make_report(
        [job],
        allocations={51: RunnerCpuAllocation(pool="jog-8vcpu", cores=EIGHT_CORES, occupied_seconds=60.0)},
        extensions={RUNNER_SIZING_EXTENSION: {"schema_version": "invalid"}},
    )
    no_samples_section = _cpu(render_markdown(no_samples))
    assert "No CPU samples recorded across 1 job (<code>jog-8vcpu</code>)" in no_samples_section
    assert "0%" not in no_samples_section and "| **Tests**" not in no_samples_section
    assert "lower cost" not in no_samples_section

    # Sparse coverage (<50%), missing peak, or bursty setup peaking near limit withholds equal-time advice
    # and never labels sparse/partial evidence as "Healthy".
    for covered, peak, expected_finding in (
        (10.0, 2.0, "sampled 17% of the time"),
        (60.0, None, "Peak CPU omitted"),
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
        sparse_section = _cpu(render_markdown(sparse))
        assert "lower cost" not in sparse_section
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
    bursty_section = _cpu(
        render_markdown(_make_report([job], extensions={RUNNER_SIZING_EXTENSION: bursty_setup_seam.model_dump(mode="json")})))
    assert "· near CPU limit" in _row(bursty_section, "Tests · setup")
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
    no_cov_section = _cpu(
        render_markdown(_make_report([job], extensions={RUNNER_SIZING_EXTENSION: no_cov_seam.model_dump(mode="json")})))
    assert "sampled" not in no_cov_section and "Sample coverage" not in no_cov_section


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
    assert "**1 shard failed**" in failed_sticky
    assert "ceiling withheld on failed shard pool" in failed_sticky

    sizing_section = _cpu(failed_sticky)
    assert "· failed" in _row(sizing_section, "Pytest")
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
    oom_sizing = _cpu(oom_sticky)
    assert "· 1 OOM kill" in _row(oom_sizing, "Pytest")
    assert "lower cost" not in oom_sizing
    # Provider telemetry section remains intact without duplicated memory/disk/network tables in Runner sizing.
    assert "Jog runner telemetry" in oom_sticky
    assert "Disk peak" not in oom_sizing


def test_an_earlier_attempt_is_never_drawn_as_a_second_row() -> None:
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

    sizing_section = _cpu(sticky)
    assert "**6.0 / 8 CPUs**" in _row(sizing_section, "Pytest")
    assert "**3.0 / 4 CPUs**" in _row(sizing_section, "Lint")
    assert "1.5 / 8" not in sizing_section
    assert sticky.count("**Shard pool ") == 2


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
    fold = sticky[sticky.index("<summary>Runners"):]
    outside_code = re.sub(r"`[^`]*`", "", fold)
    assert "<details open>" not in outside_code
    assert "&lt;details open&gt;" in _cpu(sticky)
    plain = re.sub(r"`[^`]*`", "", sticky)
    assert plain.count("<details>") == plain.count("</details>")
    assert plain.count("<summary>") == plain.count("</summary>")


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
    section = _cpu(
        render_markdown(
            _make_report(
                [docker_job],
                rates=[RunnerSkuRateV1(sku="custom", runner_label="custom-8", allocated_cores=EIGHT_CORES)],
                pricing_plugins=(),
                extensions={RUNNER_SIZING_EXTENSION: sizing.model_dump(mode="json")},
            )
        ))
    # Regression: generic phase "execution" on a Docker build must NEVER be rewritten to "Tests".
    assert "Tests" not in section
    assert "· near CPU limit" not in _row(section, "Docker build · execution")
    assert "**1.2 / 8 CPUs**" in _row(section, "Docker build · execution")
    assert "**4.0 / 8 CPUs**" in _row(section, "Docker build · Run cargo build --release")
    assert "lower cost" not in section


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
    section = _cpu(
        render_markdown(_make_report([job], extensions={RUNNER_SIZING_EXTENSION: unmeasured_cov.model_dump(mode="json")})))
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
    orphan_section = _cpu(
        render_markdown(
            _make_report([job, other_job], extensions={RUNNER_SIZING_EXTENSION: orphan_equal_time.model_dump(mode="json")})
        ))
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
    section = _cpu(
        render_markdown(
            _make_report(
                [failed_matrix, passed_matrix],
                extensions={RUNNER_SIZING_EXTENSION: seam.model_dump(mode="json")},
            )
        ))
    assert "lower cost" not in section


def test_gate_name_cannot_end_snapshot_comment() -> None:
    from ci_esta.ci_observability.github import SNAPSHOT_PATTERN
    from ci_esta.ci_observability.report import sticky_snapshot

    name = "Build --> <details open>unexpected"
    report = _make_report([_make_job(12, name, seconds=50)], gate_job=name)
    match = SNAPSHOT_PATTERN.search(render_markdown(report))
    assert match and "-->" not in match["snapshot"]
    snapshot = sticky_snapshot(report)
    assert type(snapshot).model_validate_json(match["snapshot"]) == snapshot
