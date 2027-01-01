"""Comprehensive invariant, counterexample, stability, replay, and CLI tests for historical runner sizing."""

from __future__ import annotations

import json
import random
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from ci_esta.ci_observability.models import CiObservabilityReportV1, RunnerCpuAllocation, RunnerSkuRateV1
from ci_esta.ci_observability.sizing import (
    BillingUnit,
    DecisionConfidence,
    EvidenceTier,
    GuardCode,
    GuardSeverity,
    SizingAction,
    SizingDecisionV1,
    SizingOutcomeV1,
    SizingPlanV1,
    SizingPolicyV1,
    StepPhase,
    StepSizingSampleV1,
    WorkloadScope,
    analyze_reports,
    analyze_sizing,
    charge_runner_spec,
    deduplicate_samples,
    extract_report_samples,
    resolve_runner_spec,
    unrounded_cost_usd,
)
from tests.ci_observability.sizing_builders import (
    GIB,
    make_jog_observability_report,
    make_sizing_cohort,
    make_sizing_sample,
    make_step_samples,
)
from tests.ci_observability.test_jog_support import _jog_report
from tests.test_cli import run_without_selection

BENCHMARKS_DIR = Path(__file__).resolve().parents[2] / "docs" / "benchmarks"
NAMESPACE_LABEL = "nscloud-ubuntu-24.04-amd64-4x8"
NAMESPACE_NAME = "nsc-runner-abc123"


def _saved_benchmark_reports() -> list[CiObservabilityReportV1]:
    reports: list[CiObservabilityReportV1] = []
    for path in sorted(BENCHMARKS_DIR.rglob("*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("schema_version") == "ci-observability/v1":
            reports.append(CiObservabilityReportV1.model_validate(data))
    return reports


class TestRealBenchmarkReplay:
    """Replay saved public CiObservabilityReportV1 reports from docs/benchmarks/."""

    def test_saved_public_reports_replay_conservatively_with_zero_unsafe_downsizing(self) -> None:
        """INVARIANT I1: Saved reports lacking CPU/memory telemetry never trigger automatic downsizing."""
        reports = _saved_benchmark_reports()
        assert len(reports) >= 15

        plan = analyze_reports(reports)
        assert plan.summary.jobs_evaluated > 0
        assert plan.summary.deduplicated_samples <= plan.summary.input_samples
        assert plan.summary.proven_opportunities == 0
        assert plan.summary.proven_window_savings_usd == Decimal("0")
        assert all(d.outcome.action != SizingAction.DOWNSIZE for d in plan.decisions)
        assert all(d.outcome.evidence_tier == EvidenceTier.INSUFFICIENT for d in plan.decisions)
        assert all(d.outcome.action == SizingAction.HOLD for d in plan.decisions)
        # Verify retries were faithfully observed on the multi-attempt fixture (obligation-warm-before.json).
        assert any(d.current.retried_runs > 0 for d in plan.decisions)
        # Verify critical-path signals were extracted where present.
        assert any(d.current.critical_path_samples > 0 for d in plan.decisions)

    def test_replay_is_permutation_and_duplicate_invariant(self) -> None:
        """INVARIANT: Report order and duplicated report files produce identical SizingPlanV1 JSON."""
        reports = _saved_benchmark_reports()
        baseline = analyze_reports(reports)
        reversed_plan = analyze_reports(list(reversed(reports)))
        duplicated_plan = analyze_reports([*reports, *reports[:5]])

        assert baseline.model_dump_json() == reversed_plan.model_dump_json()
        assert baseline.summary.deduplicated_samples == duplicated_plan.summary.deduplicated_samples
        assert [d.model_dump(mode="json") for d in baseline.decisions] == [
            d.model_dump(mode="json") for d in duplicated_plan.decisions
        ]
        assert duplicated_plan.summary.input_samples > baseline.summary.input_samples


class TestEndToEndReportPipelineAndCli:
    """Exercise CiObservabilityReportV1 -> extraction -> sizing engine -> offline CLI."""

    def test_jog_reports_extract_authoritative_telemetry_and_produce_vetted_candidate(self) -> None:
        reports = [
            make_jog_observability_report(
                run_id=2000 + i,
                job_id=9000 + i,
                job_name="pytest-unit",
                size="jog-8vcpu",
                wall_seconds=180.0,
                avg_cores=1.5,
                peak_cores=2.2,
                memory_anon_peak_bytes=4 * GIB,
                offset_hours=i,
                on_critical_path=False,
                peer_job_wall_seconds=300.0,
                include_shard_pool=True,
                selected_work=(500, 500),
            )
            for i in range(6)
        ]
        plan = analyze_reports(reports)
        decision = next(d for d in plan.decisions if d.outcome.job_name == "pytest-unit")
        assert decision.outcome.action == SizingAction.DOWNSIZE
        assert decision.outcome.evidence_tier == EvidenceTier.CANDIDATE
        assert decision.recommended is not None
        assert decision.recommended.target.runner_label == "jog-4vcpu"
        assert decision.current.authoritative_cost_attempts == 6
        assert decision.current.workload_scope == WorkloadScope.FULL
        assert decision.current.critical_path_samples == 6
        assert decision.current.occupancy_samples == 6
        assert decision.recommended.conservative_savings_per_pass_usd is not None
        assert decision.recommended.conservative_savings_per_pass_usd > 0
        # Candidate savings stay strictly separated from proven savings.
        assert plan.summary.proven_opportunities == 0
        assert plan.summary.proven_window_savings_usd == Decimal("0")
        assert plan.summary.candidate_opportunities >= 1
        assert plan.summary.candidate_conservative_window_savings_usd > 0

    def test_cli_sizing_outputs_valid_json_and_works_on_base_install(self, tmp_path: Path) -> None:
        report_dir = tmp_path / "reports"
        report_dir.mkdir()
        for i in range(5):
            report = make_jog_observability_report(
                run_id=3000 + i,
                job_id=7000 + i,
                job_name="lint-check",
                selected_work=(10, 10),
                size="jog-8vcpu",
                wall_seconds=120.0,
                avg_cores=0.9,
                peak_cores=1.5,
                memory_anon_peak_bytes=2 * GIB,
                offset_hours=i,
            )
            (report_dir / f"run-{i}.json").write_text(report.model_dump_json(), encoding="utf-8")

        out_path = tmp_path / "plan.json"
        result = subprocess.run(
            [sys.executable, "-m", "ci_esta.cli", "sizing", str(report_dir), "--output", str(out_path)],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        parsed = SizingPlanV1.model_validate_json(out_path.read_text(encoding="utf-8"))
        lint_decision = next(d for d in parsed.decisions if d.outcome.job_name == "lint-check")
        assert lint_decision.outcome.action == SizingAction.DOWNSIZE
        assert lint_decision.recommended is not None
        assert lint_decision.recommended.target.runner_label == "jog"

        # Verify base install (without pytest-selective) runs ci-esta sizing cleanly.
        base_result = run_without_selection("ci_esta.cli", "sizing", str(report_dir))
        assert base_result.returncode == 0, base_result.stderr
        assert SizingPlanV1.model_validate_json(base_result.stdout).summary == parsed.summary

    def test_cli_sizing_returns_exit_2_on_missing_or_invalid_input(self, tmp_path: Path) -> None:
        missing = subprocess.run(
            [sys.executable, "-m", "ci_esta.cli", "sizing", str(tmp_path / "does-not-exist.json")],
            capture_output=True,
            text=True,
        )
        assert missing.returncode == 2
        assert "Traceback" not in missing.stderr

        bad_file = tmp_path / "bad.json"
        bad_file.write_text('{"not": "a report"}', encoding="utf-8")
        invalid = subprocess.run(
            [sys.executable, "-m", "ci_esta.cli", "sizing", str(bad_file)],
            capture_output=True,
            text=True,
        )
        assert invalid.returncode == 2
        assert "Traceback" not in invalid.stderr


class TestProvenVsCandidateDistinction:
    """Verify strict epistemic separation between proven A/B savings and modelled candidates."""

    def test_comparative_history_on_both_runners_produces_proven_savings(self) -> None:
        """INVARIANT I2 & I3: Comparable runs on both runners yield PROVEN and populate proven_window_savings_usd."""
        # Earlier runs on jog-4vcpu (cheaper, fast, clean) + newer runs on jog-8vcpu (current baseline).
        alt_4 = make_sizing_cohort(
            6,
            start_run_id=100,
            start_job_id=1000,
            start_hour=0,
            job_name="api-tests",
            runner_label="jog-4vcpu",
            wall_seconds=126.0,
            avg_cores=2.0,
            peak_cores=3.1,
            memory_anon_peak_bytes=5 * GIB,
        )
        cur_8 = make_sizing_cohort(
            6,
            start_run_id=200,
            start_job_id=2000,
            start_hour=10,
            job_name="api-tests",
            runner_label="jog-8vcpu",
            wall_seconds=120.0,
            avg_cores=2.1,
            peak_cores=3.2,
            memory_anon_peak_bytes=5 * GIB,
        )
        plan = analyze_sizing([*alt_4, *cur_8])
        assert len(plan.opportunities) == 1
        decision = plan.opportunities[0]
        assert decision.outcome.action == SizingAction.DOWNSIZE
        assert decision.outcome.evidence_tier == EvidenceTier.PROVEN
        assert decision.outcome.confidence == DecisionConfidence.HIGH
        assert decision.recommended is not None
        assert decision.recommended.target.runner_label == "jog-4vcpu"
        assert decision.recommended.comparative_samples == 6
        assert plan.summary.proven_opportunities == 1
        assert plan.summary.candidate_opportunities == 0
        assert plan.summary.proven_window_savings_usd > 0
        assert plan.summary.candidate_expected_window_savings_usd == Decimal("0")
        assert plan.summary.candidate_conservative_window_savings_usd == Decimal("0")

    def test_sparse_comparative_target_cannot_claim_proven(self) -> None:
        """Only 2 observed runs on target runner cannot upgrade a modelled candidate to PROVEN."""
        alt_4 = make_sizing_cohort(
            2,
            start_run_id=100,
            start_job_id=1000,
            start_hour=0,
            job_name="api-tests",
            runner_label="jog-4vcpu",
            wall_seconds=125.0,
            avg_cores=1.5,
            peak_cores=2.5,
            memory_anon_peak_bytes=4 * GIB,
        )
        cur_8 = make_sizing_cohort(
            6,
            start_run_id=200,
            start_job_id=2000,
            start_hour=10,
            job_name="api-tests",
            runner_label="jog-8vcpu",
            wall_seconds=120.0,
            avg_cores=1.5,
            peak_cores=2.5,
            memory_anon_peak_bytes=4 * GIB,
        )
        plan = analyze_sizing([*alt_4, *cur_8])
        decision = plan.opportunities[0]
        assert decision.outcome.evidence_tier == EvidenceTier.CANDIDATE
        assert plan.summary.proven_opportunities == 0
        assert plan.summary.proven_window_savings_usd == Decimal("0")
        target_eval = next(c for c in decision.candidates if c.target.runner_label == "jog-4vcpu")
        assert any(g.code == GuardCode.TARGET_OBSERVATIONS_SPARSE for g in target_eval.guards)

    def test_comparative_target_with_failure_regression_is_blocked(self) -> None:
        alt_4_pass = make_sizing_cohort(
            5,
            start_run_id=100,
            start_job_id=1000,
            start_hour=0,
            job_name="flaky-on-small",
            runner_label="jog-4vcpu",
            wall_seconds=120.0,
            avg_cores=1.5,
            peak_cores=2.5,
            memory_anon_peak_bytes=4 * GIB,
        )
        alt_4_fail = make_sizing_cohort(
            3,
            start_run_id=150,
            start_job_id=1500,
            start_hour=5,
            job_name="flaky-on-small",
            runner_label="jog-4vcpu",
            wall_seconds=120.0,
            conclusion="failure",
            avg_cores=1.5,
            peak_cores=2.5,
            memory_anon_peak_bytes=4 * GIB,
        )
        cur_8 = make_sizing_cohort(
            6,
            start_run_id=200,
            start_job_id=2000,
            start_hour=10,
            job_name="flaky-on-small",
            runner_label="jog-8vcpu",
            wall_seconds=120.0,
            avg_cores=1.5,
            peak_cores=2.5,
            memory_anon_peak_bytes=4 * GIB,
        )
        plan = analyze_sizing([*alt_4_pass, *alt_4_fail, *cur_8])
        decision = plan.decisions[0]
        eval_4 = next(c for c in decision.candidates if c.target.runner_label == "jog-4vcpu")
        assert not eval_4.eligible
        assert any(g.code == GuardCode.FAILURE_RATE_REGRESSION for g in eval_4.guards)

    def test_comparative_queue_regression_on_critical_path_blocks_proven_switch(self) -> None:
        alt_4 = make_sizing_cohort(
            6,
            start_run_id=100,
            start_job_id=1000,
            start_hour=0,
            job_name="merge-blocker",
            runner_label="jog-4vcpu",
            wall_seconds=120.0,
            queue_seconds=95.0,
            avg_cores=1.5,
            peak_cores=2.2,
            memory_anon_peak_bytes=4 * GIB,
            on_execution_path=True,
            slack_seconds=0.0,
        )
        cur_8 = make_sizing_cohort(
            6,
            start_run_id=200,
            start_job_id=2000,
            start_hour=10,
            job_name="merge-blocker",
            runner_label="jog-8vcpu",
            wall_seconds=120.0,
            queue_seconds=3.0,
            avg_cores=1.5,
            peak_cores=2.2,
            memory_anon_peak_bytes=4 * GIB,
            on_execution_path=True,
            slack_seconds=0.0,
        )
        plan = analyze_sizing([*alt_4, *cur_8])
        decision = plan.decisions[0]
        eval_4 = next(c for c in decision.candidates if c.target.runner_label == "jog-4vcpu")
        assert not eval_4.eligible
        assert any(g.code == GuardCode.QUEUE_REGRESSION for g in eval_4.guards)


class TestSizingGuardsAndCounterexamples:
    """Explicit counterexamples covering every required guard."""

    @pytest.mark.parametrize(
        ("label", "overrides", "expected_guard"),
        [
            ("sparse_3_runs", {"count": 3}, GuardCode.SPARSE_SAMPLES),
            ("low_cpu_coverage", {"cpu_coverage": 0.30}, GuardCode.LOW_CPU_COVERAGE),
            ("missing_cpu", {"cpu_coverage": None, "avg_cores": None, "peak_cores": None}, GuardCode.MISSING_CPU_TELEMETRY),
            ("missing_peak_cpu", {"peak_cores": None}, GuardCode.MISSING_PEAK_CPU),
            ("missing_memory", {"memory_anon_peak_bytes": None, "memory_peak_bytes": None}, GuardCode.MISSING_MEMORY_TELEMETRY),
            (
                "occupancy_without_cpu",
                {"cpu_coverage": None, "avg_cores": None, "peak_cores": None, "slot_occupancy": 0.25, "configured_shards": 4},
                GuardCode.OCCUPANCY_NOT_CPU,
            ),
            ("selective_only", {"workload_scope": WorkloadScope.SELECTED}, GuardCode.SELECTIVE_ONLY_COHORT),
        ],
    )
    def test_weak_or_incomplete_evidence_blocks_downsizing(
        self,
        label: str,
        overrides: dict[str, object],
        expected_guard: GuardCode,
    ) -> None:
        count = int(overrides.pop("count", 6))  # type: ignore[arg-type]
        samples = make_sizing_cohort(count, job_name=label, runner_label="jog-8vcpu", **overrides)
        plan = analyze_sizing(samples)
        decision = plan.decisions[0]
        assert decision.outcome.action == SizingAction.HOLD
        assert decision.outcome.evidence_tier == EvidenceTier.INSUFFICIENT
        assert any(g.code == expected_guard and g.severity == GuardSeverity.BLOCKER for g in decision.guards)

    def test_high_slot_occupancy_with_low_measured_cpu_remains_eligible_candidate(self) -> None:
        """I/O-bound shards can show 92% slot occupancy while using only 1.2 CPU cores."""
        samples = make_sizing_cohort(
            6,
            job_name="io-shards",
            runner_label="jog-8vcpu",
            wall_seconds=180.0,
            avg_cores=1.1,
            peak_cores=1.8,
            memory_anon_peak_bytes=4 * GIB,
            slot_occupancy=0.92,
            configured_shards=4,
        )
        plan = analyze_sizing(samples)
        decision = plan.decisions[0]
        assert decision.outcome.action == SizingAction.DOWNSIZE
        assert decision.outcome.evidence_tier == EvidenceTier.CANDIDATE
        assert decision.recommended is not None
        assert decision.recommended.target.runner_label in {"jog", "jog-4vcpu"}

    def test_low_average_cpu_hiding_high_burst_peak_guards_downsizing(self) -> None:
        """60s job averaging 1.8 cores with a 7.5-core burst slows down sharply on 2 cores."""
        samples = make_sizing_cohort(
            6,
            job_name="bursty-build",
            runner_label="jog-8vcpu",
            wall_seconds=60.0,
            avg_cores=1.8,
            peak_cores=7.5,
            memory_anon_peak_bytes=3 * GIB,
            on_execution_path=True,
            slack_seconds=0.0,
        )
        plan = analyze_sizing(samples)
        decision = plan.decisions[0]
        eval_2 = next(c for c in decision.candidates if c.target.runner_label == "jog")
        assert not eval_2.eligible
        assert eval_2.worst_case_wall_delta_seconds is not None and eval_2.worst_case_wall_delta_seconds > 30.0
        assert any(g.code == GuardCode.CRITICAL_PATH_REGRESSION for g in eval_2.guards)

    def test_brief_setup_cpu_peak_is_isolated_while_setup_dominated_job_is_blocked(self) -> None:
        brief_setup = make_step_samples(setup_seconds=6.0, setup_cores=7.0, work_seconds=194.0, work_cores=1.4)
        long_job = make_sizing_cohort(
            6,
            start_run_id=100,
            start_job_id=1000,
            job_name="long-with-brief-setup",
            runner_label="jog-8vcpu",
            wall_seconds=200.0,
            avg_cores=1.57,
            peak_cores=7.2,
            memory_anon_peak_bytes=4 * GIB,
            on_execution_path=True,
            slack_seconds=0.0,
            steps=brief_setup,
        )
        heavy_setup = make_step_samples(setup_seconds=30.0, setup_cores=6.8, work_seconds=10.0, work_cores=1.0)
        short_setup_job = make_sizing_cohort(
            6,
            start_run_id=200,
            start_job_id=2000,
            job_name="setup-dominated-short",
            runner_label="jog-8vcpu",
            wall_seconds=40.0,
            avg_cores=5.35,
            peak_cores=7.0,
            memory_anon_peak_bytes=4 * GIB,
            on_execution_path=True,
            slack_seconds=0.0,
            steps=heavy_setup,
        )
        plan = analyze_sizing([*long_job, *short_setup_job])
        by_name = {d.outcome.job_name: d for d in plan.decisions}

        d_long = by_name["long-with-brief-setup"]
        assert d_long.current.setup_peak_isolated is True
        assert d_long.outcome.action == SizingAction.DOWNSIZE
        assert d_long.recommended is not None
        assert d_long.recommended.target.runner_label == "jog-4vcpu"
        assert any(g.code == GuardCode.SETUP_PEAK_ISOLATED for g in d_long.guards)

        d_short = by_name["setup-dominated-short"]
        assert d_short.outcome.action == SizingAction.KEEP
        eval_2 = next(c for c in d_short.candidates if c.target.runner_label == "jog")
        assert not eval_2.eligible
        assert any(g.code == GuardCode.SETUP_DOMINATED for g in eval_2.guards)

    def test_step_names_alone_stay_unknown_and_never_discount_setup_cpu_peaks(self) -> None:
        """INVARIANT: Step names without explicit StepPhase stay UNKNOWN and never authorize setup-peak discounting."""
        # Extracted GitHub/Jog steps must remain StepPhase.UNKNOWN regardless of step name.
        report = make_jog_observability_report(
            run_id=7100,
            job_id=71000,
            job_name="unnamed-phase-check",
            size="jog-8vcpu",
            wall_seconds=200.0,
            avg_cores=1.57,
            peak_cores=7.2,
            memory_anon_peak_bytes=4 * GIB,
        )
        extracted = next(s for s in extract_report_samples(report) if s.job_name == "unnamed-phase-check")
        assert extracted.steps
        assert all(step.phase == StepPhase.UNKNOWN for step in extracted.steps)

        # Identical step names ("Set up Python and restore cache") with phase=UNKNOWN must NOT isolate peak!
        unknown_phase_steps = [
            StepSizingSampleV1(step_number=1, step_name="Set up Python and restore cache", phase=StepPhase.UNKNOWN, wall_seconds=6.0, avg_cores=7.0),
            StepSizingSampleV1(step_number=2, step_name="Run test suite", phase=StepPhase.UNKNOWN, wall_seconds=194.0, avg_cores=1.4),
        ]
        samples = make_sizing_cohort(
            6,
            job_name="unclassified-steps",
            runner_label="jog-8vcpu",
            wall_seconds=200.0,
            avg_cores=1.57,
            peak_cores=7.2,
            memory_anon_peak_bytes=4 * GIB,
            on_execution_path=True,
            slack_seconds=0.0,
            steps=unknown_phase_steps,
        )
        plan = analyze_sizing(samples)
        decision = plan.decisions[0]
        assert decision.current.setup_peak_isolated is False
        assert decision.current.median_setup_wall_share is None
        eval_4 = next(c for c in decision.candidates if c.target.runner_label == "jog-4vcpu")
        # Without explicit phase classification, conservative bang-bang slowdown exceeds critical-path budget!
        assert not eval_4.eligible
        assert any(g.code == GuardCode.CRITICAL_PATH_REGRESSION for g in eval_4.guards)
        assert not any(g.code == GuardCode.SETUP_PEAK_ISOLATED for g in eval_4.guards)

    @pytest.mark.parametrize(
        ("target_wall_s", "expected_eligible", "expected_ratio"),
        [
            # jog-8vcpu ($0.0044/min) 100s vs jog-4vcpu ($0.0024/min) 165s:
            # exact unrounded P = (440 - 396) / 440 = 0.10 -> inclusive PASS!
            (165.0, True, 0.10),
            # 165.02s -> exact unrounded P = 0.099891 < 0.10 -> FAIL (must not round up to 0.10)!
            (165.02, False, 0.099891),
        ],
        ids=["exact_10pct_inclusive_pass", "just_below_10pct_reject"],
    )
    def test_unrounded_savings_threshold_enforces_p_ge_10pct_inclusive_after_overhead(
        self,
        target_wall_s: float,
        expected_eligible: bool,
        expected_ratio: float,
    ) -> None:
        """INVARIANT I5: P >= 10% inclusive is evaluated in exact Decimal on unrounded savings after overhead."""
        policy = SizingPolicyV1(
            max_critical_path_regression_seconds=100.0,
            max_critical_path_regression_ratio=1.0,
            max_wall_regression_ratio=1.0,
            min_savings_per_pass_usd=Decimal("0.000001"),
        )
        alt_4 = make_sizing_cohort(
            5,
            start_run_id=800,
            start_job_id=8000,
            start_hour=0,
            job_name="boundary-job",
            runner_label="jog-4vcpu",
            wall_seconds=target_wall_s,
            avg_cores=2.0,
            peak_cores=2.5,
            memory_anon_peak_bytes=4 * GIB,
            slack_seconds=200.0,
        )
        cur_8 = make_sizing_cohort(
            5,
            start_run_id=900,
            start_job_id=9000,
            start_hour=10,
            job_name="boundary-job",
            runner_label="jog-8vcpu",
            wall_seconds=100.0,
            avg_cores=2.0,
            peak_cores=2.5,
            memory_anon_peak_bytes=4 * GIB,
            slack_seconds=200.0,
        )
        plan = analyze_sizing([*alt_4, *cur_8], policy=policy)
        eval_4 = next(c for c in plan.decisions[0].candidates if c.target.runner_label == "jog-4vcpu")
        assert eval_4.estimated_unrounded_savings_ratio == pytest.approx(expected_ratio, abs=1e-5)
        assert eval_4.eligible is expected_eligible
        if expected_eligible:
            assert plan.decisions[0].outcome.action == SizingAction.DOWNSIZE
            assert plan.decisions[0].outcome.evidence_tier == EvidenceTier.PROVEN
        else:
            assert any(g.code == GuardCode.INSUFFICIENT_SAVINGS for g in eval_4.guards)

    def test_narrow_outcome_contract_matches_decisions_and_round_trips_json(self) -> None:
        samples = make_sizing_cohort(
            6,
            job_name="narrow-outcome-job",
            runner_label="jog-8vcpu",
            wall_seconds=180.0,
            avg_cores=1.4,
            peak_cores=2.0,
            memory_anon_peak_bytes=4 * GIB,
        )
        plan = analyze_sizing(samples)
        round_tripped = SizingPlanV1.model_validate_json(plan.model_dump_json())
        assert len(round_tripped.outcomes) == len(round_tripped.decisions) == 1
        outcome = round_tripped.outcomes[0]
        decision = round_tripped.decisions[0]
        assert isinstance(outcome, SizingOutcomeV1)
        assert outcome == decision.outcome
        assert outcome.current_runner == "jog-8vcpu"
        assert outcome.target_runner == "jog"
        assert outcome.estimated_unrounded_savings_ratio is not None and outcome.estimated_unrounded_savings_ratio >= 0.10
        assert outcome.blocker_codes == []

    def test_transient_setup_memory_spike_still_blocks_downsizing(self) -> None:
        """Memory peaks are NEVER discounted as brief setup — a 14.5 GiB spike OOMs a 16 GiB runner."""
        steps = make_step_samples(
            setup_seconds=8.0,
            setup_cores=2.0,
            work_seconds=192.0,
            work_cores=1.2,
        )
        samples = make_sizing_cohort(
            6,
            job_name="link-ram-spike",
            runner_label="jog-8vcpu",
            wall_seconds=200.0,
            avg_cores=1.2,
            peak_cores=2.1,
            memory_anon_peak_bytes=int(14.5 * GIB),
            steps=steps,
        )
        plan = analyze_sizing(samples)
        decision = plan.decisions[0]
        assert decision.outcome.action == SizingAction.KEEP
        for label in ("jog", "jog-4vcpu"):
            ev = next(c for c in decision.candidates if c.target.runner_label == label)
            assert not ev.eligible
            assert any(g.code == GuardCode.MEMORY_HEADROOM_INSUFFICIENT for g in ev.guards)

    def test_oom_kill_on_failed_attempt_blocks_downsize_and_prioritizes_upsize(self) -> None:
        passes = make_sizing_cohort(
            5,
            start_run_id=100,
            start_job_id=1000,
            job_name="oom-prone-job",
            runner_label="jog-4vcpu",
            wall_seconds=120.0,
            avg_cores=1.2,
            peak_cores=1.8,
            memory_anon_peak_bytes=13 * GIB,
        )
        oom_attempt = make_sizing_sample(
            run_id=105,
            job_id=1005,
            job_name="oom-prone-job",
            runner_label="jog-4vcpu",
            wall_seconds=70.0,
            conclusion="failure",
            avg_cores=1.5,
            peak_cores=2.0,
            memory_anon_peak_bytes=16 * GIB,
            memory_kills=1,
            offset_hours=6,
        )
        cheap_savings = make_sizing_cohort(
            8,
            start_run_id=200,
            start_job_id=2000,
            job_name="easy-downsize",
            runner_label="jog-16vcpu",
            wall_seconds=300.0,
            avg_cores=1.0,
            peak_cores=1.5,
            memory_anon_peak_bytes=2 * GIB,
        )
        plan = analyze_sizing([*passes, oom_attempt, *cheap_savings])
        assert len(plan.opportunities) == 2
        assert plan.opportunities[0].outcome.job_name == "oom-prone-job"
        assert plan.opportunities[0].outcome.rank == 1
        assert plan.opportunities[0].outcome.action == SizingAction.UPSIZE
        assert plan.opportunities[0].recommended is not None
        assert plan.opportunities[0].recommended.target.runner_label == "jog-8vcpu"
        assert plan.summary.oom_upsize_opportunities == 1
        assert plan.opportunities[1].outcome.job_name == "easy-downsize"
        assert plan.opportunities[1].outcome.rank == 2

    def test_minute_rounding_price_break_eliminates_github_downsize_savings(self) -> None:
        """54s on linux_4_core ($0.012/min = 1m = $0.012) slowing to 66s on linux_2_core ($0.006/min = 2m = $0.012)."""
        rates = [
            RunnerSkuRateV1(sku="linux_4_core", runner_label="4vcpu-runner", allocated_cores=4),
            RunnerSkuRateV1(sku="linux_2_core_advanced", runner_label="2vcpu-runner", allocated_cores=2),
        ]
        samples = make_sizing_cohort(
            6,
            job_name="near-minute-boundary",
            runner_label="4vcpu-runner",
            runner_name="GitHub Actions 1",
            wall_seconds=54.0,
            avg_cores=1.5,
            peak_cores=3.5,
            memory_anon_peak_bytes=3 * GIB,
            slack_seconds=120.0,
            rates=rates,
            pricing_plugins=(),
        )
        plan = analyze_sizing(samples, rates=rates, pricing_plugins=())
        decision = plan.decisions[0]
        eval_2 = next(c for c in decision.candidates if c.target.runner_label == "2vcpu-runner")
        assert eval_2.rounding_cliff_share == 1.0
        assert not eval_2.eligible
        assert any(g.code == GuardCode.MINUTE_ROUNDING_CLIFF for g in eval_2.guards)
        assert any(g.code == GuardCode.PRICE_BREAK_ELIMINATES_SAVINGS for g in eval_2.guards)

    def test_sublinear_jog_per_core_pricing_break_rejects_cost_increasing_downsize(self) -> None:
        """jog-8vcpu ($0.0044/min) vs jog-4vcpu ($0.0024/min) has a 1.833x break-even multiplier."""
        # 100s at 7.5 avg/peak cores on 8vcpu -> on 4vcpu takes 187.5s (1.875x > 1.833x), costing MORE!
        policy = SizingPolicyV1(
            max_critical_path_regression_seconds=200.0,
            max_critical_path_regression_ratio=2.0,
            max_wall_regression_ratio=2.0,
        )
        samples = make_sizing_cohort(
            6,
            job_name="heavy-cpu-job",
            runner_label="jog-8vcpu",
            wall_seconds=100.0,
            avg_cores=7.5,
            peak_cores=7.5,
            memory_anon_peak_bytes=4 * GIB,
            slack_seconds=300.0,
        )
        plan = analyze_sizing(samples, policy=policy)
        decision = plan.decisions[0]
        eval_4 = next(c for c in decision.candidates if c.target.runner_label == "jog-4vcpu")
        assert eval_4.break_even_slowdown_multiplier == pytest.approx(1.833, abs=0.002)
        assert eval_4.conservative_savings_per_pass_usd is not None and eval_4.conservative_savings_per_pass_usd < 0
        assert not eval_4.eligible
        assert any(g.code == GuardCode.PRICE_BREAK_ELIMINATES_SAVINGS for g in eval_4.guards)

    def test_public_free_github_runner_never_claims_dollar_savings(self) -> None:
        samples = make_sizing_cohort(
            6,
            job_name="public-oss-job",
            runner_label="ubuntu-latest",
            runner_name="GitHub Actions 2",
            repository_private=False,
            wall_seconds=90.0,
            avg_cores=0.5,
            peak_cores=0.8,
            memory_anon_peak_bytes=1 * GIB,
            pricing_plugins=(),
        )
        plan = analyze_sizing(samples, pricing_plugins=())
        decision = plan.decisions[0]
        assert decision.outcome.action == SizingAction.KEEP
        assert decision.current.total_observed_cost_usd == Decimal("0")
        slim = next(c for c in decision.candidates if c.target.runner_label == "ubuntu-slim")
        assert not slim.eligible
        assert any(g.code == GuardCode.ZERO_COST_BASELINE for g in slim.guards)

    def test_critical_path_vs_off_path_slack_and_unknown_critical_path(self) -> None:
        """Identical +18s slowdown is blocked on critical path & unknown-CP, but allowed with 120s slack."""
        common = dict(
            runner_label="jog-8vcpu",
            wall_seconds=120.0,
            avg_cores=2.5,
            peak_cores=6.0,
            memory_anon_peak_bytes=4 * GIB,
        )
        on_cp = make_sizing_cohort(6, start_run_id=100, start_job_id=1000, job_name="on-cp", on_execution_path=True, slack_seconds=0.0, **common)
        off_cp = make_sizing_cohort(6, start_run_id=200, start_job_id=2000, job_name="off-cp", on_execution_path=False, slack_seconds=120.0, **common)
        unknown_cp = make_sizing_cohort(6, start_run_id=300, start_job_id=3000, job_name="unknown-cp", critical_path_complete=False, **common)

        plan = analyze_sizing([*on_cp, *off_cp, *unknown_cp])
        by_name = {d.outcome.job_name: d for d in plan.decisions}

        eval_on = next(c for c in by_name["on-cp"].candidates if c.target.runner_label == "jog-4vcpu")
        eval_off = next(c for c in by_name["off-cp"].candidates if c.target.runner_label == "jog-4vcpu")
        eval_unk = next(c for c in by_name["unknown-cp"].candidates if c.target.runner_label == "jog-4vcpu")

        assert not eval_on.eligible and any(g.code == GuardCode.CRITICAL_PATH_REGRESSION for g in eval_on.guards)
        assert not eval_unk.eligible and any(g.code == GuardCode.CRITICAL_PATH_UNKNOWN for g in eval_unk.guards)
        assert eval_off.eligible
        assert eval_off.projected_critical_path_delta_seconds == 0.0
        assert by_name["off-cp"].outcome.action == SizingAction.DOWNSIZE

    def test_high_retry_rate_blocks_downsizing_and_includes_retry_burn_in_cost(self) -> None:
        samples = make_sizing_cohort(
            6,
            start_run_id=100,
            start_job_id=1000,
            job_name="retry-heavy",
            runner_label="jog-8vcpu",
            wall_seconds=120.0,
            avg_cores=1.0,
            peak_cores=1.5,
            memory_anon_peak_bytes=2 * GIB,
        )
        # Add failed attempt #1 for two of the six runs -> 33% retry rate.
        retries = [
            make_sizing_sample(
                run_id=100 + i,
                job_id=9000 + i,
                run_attempt=2,
                job_name="retry-heavy",
                runner_label="jog-8vcpu",
                wall_seconds=120.0,
                conclusion="failure",
                avg_cores=1.0,
                peak_cores=1.5,
                memory_anon_peak_bytes=2 * GIB,
                offset_hours=i,
            )
            for i in range(2)
        ]
        plan = analyze_sizing([*samples, *retries])
        decision = plan.decisions[0]
        assert decision.outcome.action == SizingAction.KEEP
        assert decision.current.retried_runs == 2
        assert decision.current.effective_cost_per_pass_usd is not None
        assert decision.current.median_pass_cost_usd is not None
        assert decision.current.effective_cost_per_pass_usd > decision.current.median_pass_cost_usd
        eval_4 = next(c for c in decision.candidates if c.target.runner_label == "jog-4vcpu")
        assert any(g.code == GuardCode.UNSTABLE_JOB_RETRIES for g in eval_4.guards)

    def test_queue_dominant_job_does_not_recommend_cpu_upsize(self) -> None:
        samples = make_sizing_cohort(
            6,
            job_name="queue-bound",
            runner_label="jog-4vcpu",
            wall_seconds=25.0,
            queue_seconds=120.0,
            avg_cores=3.5,
            peak_cores=3.8,
            memory_anon_peak_bytes=4 * GIB,
            on_execution_path=True,
            slack_seconds=0.0,
        )
        plan = analyze_sizing(samples)
        decision = plan.decisions[0]
        assert decision.outcome.action != SizingAction.UPSIZE
        eval_8 = next(c for c in decision.candidates if c.target.runner_label == "jog-8vcpu")
        assert any(g.code == GuardCode.QUEUE_TIME_DOMINANT for g in eval_8.guards)

    def test_mixed_selective_and_full_runs_do_not_downsize_from_selective_runs(self) -> None:
        selective = make_sizing_cohort(
            8,
            start_run_id=100,
            start_job_id=1000,
            job_name="selective-pytest",
            runner_label="jog-8vcpu",
            wall_seconds=20.0,
            avg_cores=1.0,
            peak_cores=1.5,
            memory_anon_peak_bytes=2 * GIB,
            workload_scope=WorkloadScope.SELECTED,
        )
        full = make_sizing_cohort(
            2,
            start_run_id=200,
            start_job_id=2000,
            job_name="selective-pytest",
            runner_label="jog-8vcpu",
            wall_seconds=240.0,
            avg_cores=6.2,
            peak_cores=7.4,
            memory_anon_peak_bytes=20 * GIB,
            workload_scope=WorkloadScope.FULL,
        )
        plan = analyze_sizing([*selective, *full])
        decision = plan.decisions[0]
        assert decision.outcome.action == SizingAction.HOLD
        assert decision.current.workload_scope == WorkloadScope.FULL
        assert decision.current.completed_passes == 2
        codes = {g.code for g in decision.guards}
        assert GuardCode.MIXED_WORKLOAD_SCOPE in codes
        assert GuardCode.SPARSE_SAMPLES in codes

    def test_cpu_saturated_critical_path_job_recommends_upsize_and_respects_jog_max_opt_in(self) -> None:
        samples = make_sizing_cohort(
            6,
            job_name="heavy-compile",
            runner_label="jog-4vcpu",
            wall_seconds=240.0,
            avg_cores=3.7,
            peak_cores=3.95,
            memory_anon_peak_bytes=6 * GIB,
            on_execution_path=True,
            slack_seconds=0.0,
        )
        plan = analyze_sizing(samples)
        decision = plan.decisions[0]
        assert decision.outcome.action == SizingAction.UPSIZE
        assert decision.recommended is not None
        assert decision.recommended.target.runner_label == "jog-8vcpu"
        assert all(not c.target.is_premium_tier for c in decision.candidates)

        plan_with_max = analyze_sizing(samples, policy=SizingPolicyV1(allow_jog_max=True))
        assert any(c.target.runner_label == "jog-max-8vcpu" for c in plan_with_max.decisions[0].candidates)

    def test_oom_with_zero_passing_runs_still_recommends_upsize(self) -> None:
        """Deterministic OOM failures should trigger upsize immediately without waiting for 5 passes."""
        samples = [
            make_sizing_sample(
                run_id=400 + i,
                job_id=4000 + i,
                job_name="always-ooms",
                runner_label="jog-4vcpu",
                wall_seconds=55.0,
                conclusion="failure",
                avg_cores=1.5,
                peak_cores=2.0,
                memory_anon_peak_bytes=16 * GIB,
                memory_kills=1,
                offset_hours=i,
            )
            for i in range(2)
        ]
        plan = analyze_sizing(samples)
        decision = plan.decisions[0]
        assert decision.outcome.action == SizingAction.UPSIZE
        assert decision.recommended is not None
        assert decision.recommended.target.runner_label == "jog-8vcpu"
        assert plan.summary.oom_upsize_opportunities == 1

    def test_high_memory_pressure_without_oom_recommends_upsize(self) -> None:
        samples = make_sizing_cohort(
            6,
            job_name="near-oom-ceiling",
            runner_label="jog-4vcpu",
            wall_seconds=120.0,
            avg_cores=1.4,
            peak_cores=2.0,
            memory_anon_peak_bytes=int(14.5 * GIB),
        )
        plan = analyze_sizing(samples)
        decision = plan.decisions[0]
        assert decision.outcome.action == SizingAction.UPSIZE
        assert decision.recommended is not None
        assert decision.recommended.target.runner_label == "jog-8vcpu"
        assert any(g.code == GuardCode.MEMORY_PRESSURE_HIGH for g in decision.guards)

    def test_comparative_proof_succeeds_without_cpu_counters_while_single_runner_holds(self) -> None:
        """Observed A/B runs on both runners prove savings directly; single-runner without CPU must hold."""
        alt_4 = make_sizing_cohort(
            5,
            start_run_id=500,
            start_job_id=5000,
            start_hour=0,
            job_name="ab-no-cpu",
            runner_label="jog-4vcpu",
            wall_seconds=125.0,
            cpu_coverage=None,
            avg_cores=None,
            peak_cores=None,
            memory_anon_peak_bytes=None,
        )
        cur_8 = make_sizing_cohort(
            5,
            start_run_id=600,
            start_job_id=6000,
            start_hour=10,
            job_name="ab-no-cpu",
            runner_label="jog-8vcpu",
            wall_seconds=120.0,
            cpu_coverage=None,
            avg_cores=None,
            peak_cores=None,
            memory_anon_peak_bytes=None,
        )
        single_only = analyze_sizing(cur_8)
        assert single_only.decisions[0].outcome.action == SizingAction.HOLD
        assert single_only.decisions[0].outcome.evidence_tier == EvidenceTier.INSUFFICIENT

        both = analyze_sizing([*alt_4, *cur_8])
        assert both.decisions[0].outcome.action == SizingAction.DOWNSIZE
        assert both.decisions[0].outcome.evidence_tier == EvidenceTier.PROVEN
        assert both.decisions[0].recommended is not None
        assert both.decisions[0].recommended.target.runner_label == "jog-4vcpu"


class TestStabilityRankingAndContractInvariants:
    """Verify ranking order, outlier stability, deduplication, and Pydantic model invariants."""

    def test_single_slow_outlier_does_not_destabilize_decision(self) -> None:
        normal = make_sizing_cohort(
            9,
            start_run_id=100,
            start_job_id=1000,
            job_name="stable-job",
            runner_label="jog-8vcpu",
            wall_seconds=120.0,
            avg_cores=1.4,
            peak_cores=2.0,
            memory_anon_peak_bytes=4 * GIB,
        )
        outlier = make_sizing_sample(
            run_id=199,
            job_id=1999,
            job_name="stable-job",
            runner_label="jog-8vcpu",
            wall_seconds=180.0,
            avg_cores=1.8,
            peak_cores=2.5,
            memory_anon_peak_bytes=4 * GIB,
            offset_hours=20,
        )
        base_plan = analyze_sizing(normal)
        outlier_plan = analyze_sizing([*normal, outlier])
        assert base_plan.decisions[0].outcome.action == outlier_plan.decisions[0].outcome.action == SizingAction.DOWNSIZE
        assert base_plan.decisions[0].recommended is not None and outlier_plan.decisions[0].recommended is not None
        assert base_plan.decisions[0].recommended.target.runner_label == outlier_plan.decisions[0].recommended.target.runner_label

    def test_ranking_orders_oom_then_proven_then_candidate_by_savings_and_is_order_invariant(self) -> None:
        oom_job = [
            *make_sizing_cohort(5, start_run_id=10, start_job_id=100, job_name="job-oom", runner_label="jog-4vcpu", memory_anon_peak_bytes=12 * GIB),
            make_sizing_sample(run_id=16, job_id=106, job_name="job-oom", runner_label="jog-4vcpu", conclusion="failure", memory_anon_peak_bytes=15 * GIB, memory_kills=1, offset_hours=6),
        ]
        proven_job = [
            *make_sizing_cohort(6, start_run_id=20, start_job_id=200, start_hour=0, job_name="job-proven", runner_label="jog-4vcpu", wall_seconds=125.0, avg_cores=1.8, peak_cores=2.5, memory_anon_peak_bytes=4 * GIB),
            *make_sizing_cohort(6, start_run_id=30, start_job_id=300, start_hour=10, job_name="job-proven", runner_label="jog-8vcpu", wall_seconds=120.0, avg_cores=1.8, peak_cores=2.5, memory_anon_peak_bytes=4 * GIB),
        ]
        big_cand = make_sizing_cohort(10, start_run_id=40, start_job_id=400, job_name="job-cand-big", runner_label="jog-16vcpu", wall_seconds=300.0, avg_cores=1.2, peak_cores=1.8, memory_anon_peak_bytes=3 * GIB)
        small_cand = make_sizing_cohort(6, start_run_id=60, start_job_id=600, job_name="job-cand-small", runner_label="jog-8vcpu", wall_seconds=90.0, avg_cores=1.0, peak_cores=1.5, memory_anon_peak_bytes=2 * GIB)

        all_samples = [*small_cand, *big_cand, *proven_job, *oom_job]
        plan_a = analyze_sizing(all_samples)
        shuffled = list(all_samples)
        random.Random(42).shuffle(shuffled)
        plan_b = analyze_sizing(shuffled)

        assert plan_a.model_dump_json() == plan_b.model_dump_json()
        assert [d.outcome.job_name for d in plan_a.opportunities] == ["job-oom", "job-proven", "job-cand-big", "job-cand-small"]
        assert [d.outcome.rank for d in plan_a.opportunities] == [1, 2, 3, 4]

    def test_deduplication_prefers_more_complete_terminal_observation(self) -> None:
        in_progress = make_sizing_sample(run_id=50, job_id=500, status="in_progress", conclusion=None, wall_seconds=30.0, cpu_coverage=None, avg_cores=None, peak_cores=None)
        completed = make_sizing_sample(run_id=50, job_id=500, status="completed", conclusion="success", wall_seconds=120.0, cpu_coverage=0.98, avg_cores=1.5, peak_cores=2.2)
        assert deduplicate_samples([in_progress, completed]) == [completed]
        assert deduplicate_samples([completed, in_progress]) == [completed]

    def test_model_enforces_epistemic_invariants_directly(self) -> None:
        sample = make_sizing_sample()
        plan = analyze_sizing([sample])
        cohort = plan.decisions[0].current
        with pytest.raises(ValueError, match="insufficient evidence cannot recommend downsizing"):
            SizingDecisionV1(
                outcome=SizingOutcomeV1(
                    repository=sample.repository,
                    workflow_name=sample.workflow_name,
                    job_name=sample.job_name,
                    job_family=sample.job_family,
                    action=SizingAction.DOWNSIZE,
                    evidence_tier=EvidenceTier.INSUFFICIENT,
                    confidence=DecisionConfidence.LOW,
                    current_runner=cohort.runner.runner_label,
                    sample_count=cohort.completed_passes,
                ),
                current=cohort,
                recommended=None,
            )
        with pytest.raises(ValueError, match="requires a recommended candidate"):
            SizingDecisionV1(
                outcome=SizingOutcomeV1(
                    repository=sample.repository,
                    workflow_name=sample.workflow_name,
                    job_name=sample.job_name,
                    job_family=sample.job_family,
                    action=SizingAction.DOWNSIZE,
                    evidence_tier=EvidenceTier.CANDIDATE,
                    confidence=DecisionConfidence.HIGH,
                    current_runner=cohort.runner.runner_label,
                    sample_count=cohort.completed_passes,
                ),
                current=cohort,
                recommended=None,
            )

    def test_runner_spec_pricing_matches_jog_and_github_contracts(self) -> None:
        jog_spec = resolve_runner_spec(["jog-8vcpu"], runner_name="jog-1")
        assert jog_spec.billing_unit == BillingUnit.PER_SECOND
        assert charge_runner_spec(jog_spec, 61.0) == Decimal("0.004474")
        assert unrounded_cost_usd(jog_spec, 60.0) == Decimal("0.0044")
        gh_spec = resolve_runner_spec(["ubuntu-latest"], repository_private=True, pricing_plugins=())
        assert gh_spec.billing_unit == BillingUnit.PER_MINUTE
        assert charge_runner_spec(gh_spec, 61.0) == Decimal("0.012")


@pytest.mark.parametrize("current_scope,target_scope", [
    (WorkloadScope.SELECTED, WorkloadScope.SELECTED),
    (WorkloadScope.SELECTED, WorkloadScope.FULL),
    (WorkloadScope.FULL, WorkloadScope.UNKNOWN),
    (WorkloadScope.UNKNOWN, WorkloadScope.UNKNOWN),
])
def test_direct_comparison_cannot_prove_full_suite_savings_on_unverified_scope(
    current_scope: WorkloadScope, target_scope: WorkloadScope,
) -> None:
    target = make_sizing_cohort(6, start_job_id=5, start_run_id=1, start_hour=0,
                                runner_label="jog-4vcpu", workload_scope=target_scope)
    current = make_sizing_cohort(6, start_job_id=25, start_run_id=21, start_hour=10,
                                 runner_label="jog-8vcpu", workload_scope=current_scope)
    decision = analyze_sizing(target + current).decisions[0]
    assert decision.outcome.evidence_tier != EvidenceTier.PROVEN
    assert not next(c for c in decision.candidates if c.target.runner_label == "jog-4vcpu").eligible
    if current_scope != WorkloadScope.FULL:
        assert decision.outcome.action != SizingAction.DOWNSIZE


def test_equally_complete_duplicate_samples_preserve_oom_regardless_of_input_order() -> None:
    first = make_sizing_sample()
    oom = first.model_copy(update={"memory_kills": 1})
    assert deduplicate_samples([first, oom]) == deduplicate_samples([oom, first]) == [oom]

def test_step_proof_and_provider_identity_are_bound_to_the_same_attempt() -> None:
    from ci_esta.measurements import CacheMeasurement

    report = make_jog_observability_report(run_id=701, job_id=42, selected_work=(10, 10))
    job = report.latest_attempt_jobs[0]
    step = job.steps[0]
    cache = CacheMeasurement(
        job=job.name, scope="uv", run_id=701, run_attempt=1, head_sha=report.provenance.head_sha,
        runner_name=job.runner_name, started_at=step.started_at, completed_at=step.completed_at,
        outcome="hit", sync_seconds=step.wall_seconds,
    )
    report = report.model_copy(update={"measurements": [cache]})
    sample, peer, _ = extract_report_samples(report)
    assert sample.steps[0].phase == StepPhase.SETUP and sample.steps[0].avg_cores == 2.2
    assert sample.steps[1].phase == StepPhase.UNKNOWN
    assert peer.workload_scope == WorkloadScope.UNKNOWN
    report.extensions["ci-esta.runner-providers"]["jog"]["jobs"]["42"]["run_attempt"] = 2
    stale = extract_report_samples(report)[0]
    assert not stale.cost_is_authoritative and stale.peak_cores is None
    assert stale.steps[0].avg_cores is None


def test_sticky_history_prices_only_matching_full_jobs(tmp_path: Path) -> None:
    from ci_esta.ci_observability.report import render_markdown
    from ci_esta.ci_observability.sizing.sticky import with_sizing_history

    for i in range(5):
        prior = make_jog_observability_report(run_id=300+i, job_id=500+i, offset_hours=i, selected_work=(10, 10))
        (tmp_path / f"{i}.json").write_text(prior.model_dump_json(), encoding="utf-8")
    for selected, killed, expected in [(10, 0, True), (2, 0, False), (10, 1, False)]:
        report = make_jog_observability_report(
            run_id=306, job_id=506, offset_hours=6, selected_work=(selected, 10), memory_kills=killed,
        )
        allocation = RunnerCpuAllocation(pool="jog-8vcpu", cores=8, occupied_seconds=120,
                                         covered_seconds=120, used_core_seconds=192, peak_sampled_cores=2.2)
        jobs = list(report.billing_jobs)
        jobs[0] = jobs[0].model_copy(update={"cpu_allocation": allocation})
        report = report.model_copy(update={"billing_jobs": jobs, "latest_attempt_jobs": jobs})
        assert "lower cost" not in render_markdown(report)
        enriched = with_sizing_history(report, tmp_path)
        assert ("lower cost" in render_markdown(enriched)) == expected
        if expected:
            assert "jog-8vcpu → jog" in render_markdown(enriched)
            other = report.model_copy(update={"provenance": report.provenance.model_copy(update={"repository": "else/other"})})
            assert with_sizing_history(other, tmp_path) is other
            assert with_sizing_history(enriched, tmp_path) is enriched


@pytest.mark.parametrize("killed_runner,passes", [("jog-4vcpu", 1), ("jog-4vcpu", 6), ("jog-8vcpu", 6)])
def test_filtered_attempts_still_block_unsafe_downsizes(killed_runner: str, passes: int) -> None:
    prior = make_sizing_cohort(passes, start_run_id=1, start_job_id=10, runner_label="jog-4vcpu")
    current = make_sizing_cohort(6, start_hour=15, runner_label="jog-8vcpu")
    failed = make_sizing_sample(run_id=30, job_id=40, offset_hours=10, runner_label=killed_runner,
                                conclusion="failure", memory_kills=1, workload_scope=WorkloadScope.UNKNOWN)
    decision = analyze_sizing([*prior, failed, *current]).decisions[0]
    candidate = next(c for c in decision.candidates if c.target.runner_label == "jog-4vcpu")
    assert not candidate.eligible
    assert any(g.code == GuardCode.OOM_KILLS_OBSERVED for g in candidate.guards)


@pytest.mark.parametrize("label,sibling", [
    ("ubuntu-26.04", "ubuntu-24.04"), ("ubuntu-26.04-arm", "ubuntu-24.04-arm"),
    ("windows-2025-vs2026", "windows-2025"), ("windows-11-vs2026-arm", "windows-11-arm"),
    ("xcode-27", "macos-26"), ("macos-26-intel", "macos-15-intel"),
])
def test_new_standard_labels_size_like_their_siblings(label: str, sibling: str) -> None:
    new, known = (resolve_runner_spec([name], repository_private=True, pricing_plugins=()) for name in (label, sibling))
    assert new.runner_label == label
    assert new.model_copy(update={"runner_label": sibling}) == known


@pytest.mark.parametrize("plugins", [("namespace",), ("auto",), ()])
def test_namespace_has_no_sizing_price_or_cores(plugins: tuple[str, ...]) -> None:
    spec = resolve_runner_spec([NAMESPACE_LABEL], runner_name=NAMESPACE_NAME, pricing_plugins=plugins,
                               observed_cores=4.0)
    assert (spec.runner_label, spec.provider, spec.family) == (NAMESPACE_LABEL, "custom", "custom")
    assert spec.cores is None and spec.usd_per_minute is None
    assert spec.billing_unit == BillingUnit.UNKNOWN
    assert charge_runner_spec(spec, 61.0) is None


def test_an_explicit_rate_still_prices_a_namespace_label_in_sizing() -> None:
    rate = RunnerSkuRateV1(sku="custom", runner_label=NAMESPACE_LABEL, usd_per_minute=Decimal("0.006"),
                           allocated_cores=4)
    spec = resolve_runner_spec([NAMESPACE_LABEL], runner_name=NAMESPACE_NAME, rates=[rate])
    assert (spec.cores, spec.usd_per_minute, spec.billing_unit) == (4.0, Decimal("0.006"), BillingUnit.PER_MINUTE)
    assert charge_runner_spec(spec, 61.0) == Decimal("0.012")


def test_selecting_jog_by_name_still_prices_it_in_sizing() -> None:
    spec = resolve_runner_spec(["jog-8vcpu"], pricing_plugins=("jog",))
    assert (spec.provider, spec.cores, spec.billing_unit) == ("jog", 8.0, BillingUnit.PER_SECOND)
    assert charge_runner_spec(spec, 61.0) == Decimal("0.004474")


@pytest.mark.parametrize("plugins", [("namespace",), ("auto",)])
def test_saved_namespace_report_is_not_repriced(plugins: tuple[str, ...]) -> None:
    report = _jog_report([NAMESPACE_LABEL], runner_name=NAMESPACE_NAME, pricing_plugins=("namespace",))
    assert report.runner_cost.estimated_cost_usd == Decimal("0.006")
    sample, = extract_report_samples(report, pricing_plugins=plugins)
    assert sample.provider == "custom"
    assert sample.estimated_cost_usd is None and sample.allocated_cores is None


def test_a_cheaper_namespace_history_is_never_recommended() -> None:
    """The same job ran for less on Namespace, but sizing cannot replay that provider's billing."""
    label = "nscloud-ubuntu-24.04-amd64-1x2"
    earlier = make_sizing_cohort(6, start_run_id=1, start_job_id=10, runner_label=label, runner_name=NAMESPACE_NAME,
                                 wall_seconds=60.0)
    current = make_sizing_cohort(6, start_hour=15, runner_label="ubuntu-latest", runner_name="GitHub Actions 1")
    decision, = analyze_sizing([*earlier, *current], pricing_plugins=("auto", "namespace")).decisions
    assert decision.outcome.current_runner == "ubuntu-latest"
    assert decision.outcome.current_cost_per_pass_usd == Decimal("0.012")
    candidate = next(c for c in decision.candidates if c.target.runner_label == label)
    assert not candidate.eligible
    assert any(g.code == GuardCode.UNPRICED_RUNNER and g.severity == GuardSeverity.BLOCKER for g in candidate.guards)
    assert decision.outcome.target_runner != label


def test_namespace_cores_cannot_make_it_an_oom_upsize() -> None:
    """An upsize after an OOM kill needs no price, so known cores alone would make Namespace eligible."""
    label = "nscloud-ubuntu-24.04-amd64-16x32"
    earlier = [
        sample.model_copy(update={"allocated_cores": 16.0})
        for sample in make_sizing_cohort(2, start_run_id=1, start_job_id=10, runner_label=label,
                                         runner_name=NAMESPACE_NAME)
    ]
    current = make_sizing_cohort(6, start_hour=15, runner_label="jog-8vcpu", memory_kills=1)
    decision, = analyze_sizing([*earlier, *current], policy=SizingPolicyV1(allow_cross_provider=True),
                               pricing_plugins=("auto", "namespace")).decisions
    assert decision.outcome.current_runner == "jog-8vcpu"
    assert not next(c for c in decision.candidates if c.target.runner_label == label).eligible
    assert decision.outcome.target_runner != label


def test_enabling_namespace_does_not_change_jog_sizing() -> None:
    samples = make_sizing_cohort(6, runner_label="jog-8vcpu")
    jog_only = analyze_sizing(samples, pricing_plugins=("auto",))
    both = analyze_sizing(samples, pricing_plugins=("auto", "namespace"))
    assert jog_only.decisions[0].outcome.current_cost_per_pass_usd == Decimal("0.0088")
    assert both.model_dump_json() == jog_only.model_dump_json()
