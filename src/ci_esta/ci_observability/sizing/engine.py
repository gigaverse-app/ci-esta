"""Historical runner sizing, guard evaluation, tradeoff quantification, and opportunity ranking."""

from __future__ import annotations

import math
import statistics
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from typing import TypeVar

from ci_esta.ci_observability.models import CiObservabilityReportV1, RunnerSkuRateV1
from ci_esta.ci_observability.sizing.catalog import (
    candidate_runners_for,
    charge_runner_spec,
    resolve_runner_spec,
    unrounded_cost_fraction,
    unrounded_cost_usd,
)
from ci_esta.ci_observability.sizing.extract import deduplicate_samples, extract_reports
from ci_esta.ci_observability.sizing.models import (
    BillingUnit,
    CandidateEvaluationV1,
    CohortStatsV1,
    DecisionConfidence,
    EvidenceTier,
    GuardCode,
    GuardSeverity,
    JobSizingSampleV1,
    RunnerSpecV1,
    SizingAction,
    SizingDecisionV1,
    SizingGuardV1,
    SizingOutcomeV1,
    SizingPlanV1,
    SizingPolicyV1,
    SizingSummaryV1,
    StepPhase,
    WorkloadScope,
)

MICRODOLLAR = Decimal("0.000001")
_FAILED_CONCLUSIONS = frozenset({"failure", "timed_out"})
_INSUFFICIENCY_CODES = frozenset(
    {
        GuardCode.SPARSE_SAMPLES,
        GuardCode.MISSING_CPU_TELEMETRY,
        GuardCode.LOW_CPU_COVERAGE,
        GuardCode.MISSING_PEAK_CPU,
        GuardCode.OCCUPANCY_NOT_CPU,
        GuardCode.MISSING_MEMORY_TELEMETRY,
        GuardCode.UNPRICED_RUNNER,
        GuardCode.SELECTIVE_ONLY_COHORT,
        GuardCode.UNKNOWN_WORKLOAD_SCOPE,
    }
)
_TNum = TypeVar("_TNum", int, float)


@dataclass(frozen=True)
class _CostRollup:
    priced_attempts: int
    authoritative_attempts: int
    total_cost: Decimal | None
    median_pass_cost: Decimal | None
    effective_cost_per_pass: Decimal | None
    effective_unrounded_cost_per_pass: Decimal | None


def _guard(
    code: GuardCode,
    severity: GuardSeverity,
    detail: str,
    *,
    observed: float | None = None,
    threshold: float | None = None,
) -> SizingGuardV1:
    return SizingGuardV1(code=code, severity=severity, detail=detail, observed=observed, threshold=threshold)


def _quantile(values: Sequence[_TNum], quantile: float) -> _TNum | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(quantile * len(ordered)) - 1))
    return ordered[index]


def _decimal_median(values: Sequence[Decimal]) -> Decimal | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[mid]
    return ((ordered[mid - 1] + ordered[mid]) / Decimal(2)).quantize(MICRODOLLAR)


def _quantize_usd(value: Decimal) -> Decimal:
    return value.quantize(MICRODOLLAR)


def _break_even_multiplier(current: RunnerSpecV1, target: RunnerSpecV1) -> float | None:
    if current.usd_per_minute and target.usd_per_minute and target.usd_per_minute > 0:
        return round(float(current.usd_per_minute / target.usd_per_minute), 3)
    return None


def _sample_timestamp(sample: JobSizingSampleV1) -> tuple[float, int, int]:
    dt = sample.completed_at or sample.started_at or sample.observed_at
    return (dt.timestamp() if dt is not None else 0.0, sample.run_id, sample.run_attempt)


def _resolve_sample_spec(
    sample: JobSizingSampleV1,
    *,
    rates: Sequence[RunnerSkuRateV1],
    pricing_plugins: tuple[str, ...],
) -> RunnerSpecV1:
    labels = list(sample.runner_labels) if sample.runner_labels else ([sample.runner_label] if sample.runner_label else [])
    return resolve_runner_spec(
        labels,
        runner_name=sample.runner_name,
        rates=rates,
        repository_private=sample.repository_private,
        pricing_plugins=pricing_plugins,
        observed_cores=sample.allocated_cores,
        observed_memory_limit_bytes=sample.memory_limit_bytes,
        explicit_sku=sample.sku,
    )


def _sample_is_pass(sample: JobSizingSampleV1) -> bool:
    return sample.status == "completed" and sample.conclusion == "success" and sample.wall_seconds is not None and sample.wall_seconds > 0


def _step_setup_profile(sample: JobSizingSampleV1, policy: SizingPolicyV1) -> tuple[float | None, bool]:
    """Return ``(setup_wall_share, setup_peak_isolated)`` using explicit step phases only.

    INVARIANT: Steps with ``StepPhase.UNKNOWN`` are never inferred from step names and
    never authorize discounting a setup CPU peak.
    """
    classified = [step for step in sample.steps if step.phase != StepPhase.UNKNOWN and step.wall_seconds > 0]
    total_wall = sum(step.wall_seconds for step in sample.steps)
    if not classified or total_wall <= 0:
        return None, False
    setup_steps = [step for step in classified if step.phase == StepPhase.SETUP]
    work_steps = [step for step in classified if step.phase == StepPhase.WORK]
    if not setup_steps:
        return 0.0, False
    setup_share = min(sum(step.wall_seconds for step in setup_steps) / total_wall, 1.0)
    setup_cores = [step.avg_cores for step in setup_steps if step.avg_cores is not None]
    work_cores = [step.avg_cores for step in work_steps if step.avg_cores is not None]
    if not setup_cores or not work_cores or any(
        step.wall_seconds > 0 and (step.phase not in {StepPhase.SETUP, StepPhase.WORK} or step.avg_cores is None)
        for step in sample.steps
    ):
        return setup_share, False
    max_setup, max_work = max(setup_cores), max(work_cores)
    peak_matches_setup = sample.peak_cores is None or max_setup >= 0.70 * sample.peak_cores
    isolated = setup_share <= policy.setup_peak_max_wall_share and max_setup > max_work * 1.5 and peak_matches_setup
    return setup_share, isolated


def _select_comparable_scope(
    samples: Sequence[JobSizingSampleV1],
) -> tuple[WorkloadScope, list[JobSizingSampleV1], list[SizingGuardV1]]:
    """Prevent selective PR runs from diluting full-suite resource requirements."""
    full_samples = [s for s in samples if s.workload_scope == WorkloadScope.FULL]
    selected_samples = [s for s in samples if s.workload_scope == WorkloadScope.SELECTED]
    if full_samples and selected_samples:
        guard = _guard(
            GuardCode.MIXED_WORKLOAD_SCOPE,
            GuardSeverity.CAUTION,
            f"History mixes {len(full_samples)} full-scope and {len(selected_samples)} selective-scope attempts; evaluating full-scope subset.",
            observed=float(len(full_samples)),
            threshold=float(len(samples)),
        )
        return WorkloadScope.FULL, full_samples, [guard]
    if selected_samples and not full_samples:
        guard = _guard(
            GuardCode.SELECTIVE_ONLY_COHORT,
            GuardSeverity.BLOCKER,
            f"All {len(selected_samples)} comparable attempts ran in selective scope; full-suite headroom is unverified.",
            observed=float(len(selected_samples)),
        )
        return WorkloadScope.SELECTED, selected_samples, [guard]
    if full_samples:
        return WorkloadScope.FULL, full_samples, []
    return WorkloadScope.UNKNOWN, list(samples), [
        _guard(GuardCode.UNKNOWN_WORKLOAD_SCOPE, GuardSeverity.BLOCKER, "Workload scope is unavailable.")
    ]


def _summarize_costs(
    spec: RunnerSpecV1,
    non_skipped: Sequence[JobSizingSampleV1],
    passes: Sequence[JobSizingSampleV1],
) -> _CostRollup:
    timed = [s for s in non_skipped if s.wall_seconds is not None and s.wall_seconds > 0]
    attempt_costs: list[Decimal] = []
    unrounded_costs: list[Decimal] = []
    pass_costs: list[Decimal] = []
    authoritative = 0
    for sample in timed:
        assert sample.wall_seconds is not None
        cost = sample.effective_cost_usd or charge_runner_spec(spec, sample.wall_seconds)
        raw_cost = unrounded_cost_usd(spec, sample.billed_seconds or sample.wall_seconds)
        if raw_cost is None and cost is not None:
            raw_cost = cost
        if cost is not None:
            attempt_costs.append(cost)
            if sample.cost_is_authoritative:
                authoritative += 1
            if _sample_is_pass(sample):
                pass_costs.append(cost)
        if raw_cost is not None:
            unrounded_costs.append(raw_cost)
    all_priced = bool(timed) and len(attempt_costs) == len(timed)
    total = _quantize_usd(sum(attempt_costs, start=Decimal(0))) if all_priced else None
    median_pass = _decimal_median(pass_costs) if len(pass_costs) == len(passes) and pass_costs else None
    effective_pp = _quantize_usd(total / Decimal(len(passes))) if total is not None and passes else None
    effective_unrounded = (
        sum(unrounded_costs, start=Decimal(0)) / Decimal(len(passes))
        if bool(timed) and len(unrounded_costs) == len(timed) and passes
        else None
    )
    return _CostRollup(len(attempt_costs), authoritative, total, median_pass, effective_pp, effective_unrounded)


def _summarize_cohort(
    spec: RunnerSpecV1,
    scope: WorkloadScope,
    samples: Sequence[JobSizingSampleV1],
    policy: SizingPolicyV1,
    *,
    all_attempts: Sequence[JobSizingSampleV1],
) -> CohortStatsV1:
    non_skipped = [s for s in samples if s.conclusion != "skipped"]
    passes = [s for s in non_skipped if _sample_is_pass(s)]
    failed = [s for s in non_skipped if s.status == "completed" and s.conclusion in _FAILED_CONCLUSIONS]
    cancelled = [s for s in non_skipped if s.conclusion == "cancelled"]

    attempts_by_run: dict[int, list[JobSizingSampleV1]] = {}
    for sample in non_skipped:
        attempts_by_run.setdefault(sample.run_id, []).append(sample)
    distinct_runs = len(attempts_by_run)
    retried_runs = sum(1 for g in attempts_by_run.values() if len(g) > 1 or any(s.run_attempt > 1 for s in g))

    walls = [s.wall_seconds for s in passes if s.wall_seconds is not None]
    queues = [s.queue_seconds for s in passes if s.queue_seconds is not None]
    cpu_pairs = [(cov, avg) for s in passes if (cov := s.cpu_coverage_ratio) is not None and (avg := s.avg_cores) is not None]
    cpu_covs = [cov for cov, _ in cpu_pairs]
    avg_cores_list = [avg for _, avg in cpu_pairs]
    peaks = [s.peak_cores for s in passes if s.peak_cores is not None]
    mem_peaks = [mem for s in non_skipped if (mem := s.effective_memory_peak_bytes) is not None]
    occupancies = [s.slot_occupancy for s in passes if s.slot_occupancy is not None]
    shard_counts = [s.configured_shards for s in passes if s.configured_shards is not None]

    setup_profiles = [_step_setup_profile(s, policy) for s in passes]
    setup_shares = [share for share, _ in setup_profiles if share is not None]
    explicit_step_cpu = sum(1 for s in passes if any(st.phase != StepPhase.UNKNOWN and st.avg_cores is not None for st in s.steps))
    isolated_count = sum(1 for _, iso in setup_profiles if iso)

    cp_passes = [s for s in passes if s.critical_path_complete]
    cp_hits = sum(1 for s in cp_passes if s.on_execution_path or s.on_observed_path)
    slacks = [s.slack_seconds for s in cp_passes if s.slack_seconds is not None]
    costs = _summarize_costs(spec, non_skipped, passes)
    decisive = len(passes) + len(failed)
    p95_wall, p95_queue = _quantile(walls, 0.95), _quantile(queues, 0.95)
    p95_avg, p95_peak, p10_slack = _quantile(avg_cores_list, 0.95), _quantile(peaks, 0.95), _quantile(slacks, 0.10)

    return CohortStatsV1(
        runner=spec,
        workload_scope=scope,
        distinct_runs=distinct_runs,
        total_attempts=len(non_skipped),
        completed_passes=len(passes),
        failed_attempts=len(failed),
        cancelled_attempts=len(cancelled),
        retried_runs=retried_runs,
        pass_rate=round(len(passes) / decisive, 4) if decisive > 0 else None,
        retry_rate=round(retried_runs / distinct_runs, 4) if distinct_runs > 0 else None,
        median_wall_seconds=round(statistics.median(walls), 2) if walls else None,
        p95_wall_seconds=round(p95_wall, 2) if p95_wall is not None else None,
        median_queue_seconds=round(statistics.median(queues), 2) if queues else None,
        p95_queue_seconds=round(p95_queue, 2) if p95_queue is not None else None,
        cpu_samples=len(avg_cores_list),
        median_cpu_coverage=round(statistics.median(cpu_covs), 4) if cpu_covs else None,
        median_avg_cores=round(statistics.median(avg_cores_list), 3) if avg_cores_list else None,
        p95_avg_cores=round(p95_avg, 3) if p95_avg is not None else None,
        peak_cpu_samples=len(peaks),
        p95_peak_cores=round(p95_peak, 3) if p95_peak is not None else None,
        max_peak_cores=round(max(peaks), 3) if peaks else None,
        memory_samples=len(mem_peaks),
        p95_memory_peak_bytes=_quantile(mem_peaks, 0.95),
        max_memory_peak_bytes=max(mem_peaks) if mem_peaks else None,
        # A kill on a partial or unknown workload remains relevant to the same runner.
        memory_kills=sum(s.memory_kills for s in all_attempts),
        occupancy_samples=len(occupancies),
        median_slot_occupancy=round(statistics.median(occupancies), 4) if occupancies else None,
        max_configured_shards=max(shard_counts) if shard_counts else None,
        median_setup_wall_share=round(statistics.median(setup_shares), 4) if setup_shares else None,
        setup_peak_isolated=explicit_step_cpu > 0 and (isolated_count / explicit_step_cpu) >= 0.60,
        critical_path_samples=len(cp_passes),
        critical_path_rate=round(cp_hits / len(cp_passes), 4) if cp_passes else None,
        p10_slack_seconds=round(p10_slack, 2) if p10_slack is not None else None,
        median_slack_seconds=round(statistics.median(slacks), 2) if slacks else None,
        priced_attempts=costs.priced_attempts,
        authoritative_cost_attempts=costs.authoritative_attempts,
        total_observed_cost_usd=costs.total_cost,
        median_pass_cost_usd=costs.median_pass_cost,
        effective_cost_per_pass_usd=costs.effective_cost_per_pass,
        effective_unrounded_cost_per_pass_usd=costs.effective_unrounded_cost_per_pass,
    )


def _action_for_transition(current: RunnerSpecV1, target: RunnerSpecV1) -> SizingAction:
    if current.cores is not None and target.cores is not None:
        if target.cores < current.cores:
            return SizingAction.DOWNSIZE
        if target.cores > current.cores:
            return SizingAction.UPSIZE
    if target.provider != current.provider:
        return SizingAction.SWITCH_PROVIDER
    if current.is_premium_tier != target.is_premium_tier:
        return SizingAction.DOWNSIZE if current.is_premium_tier else SizingAction.UPSIZE
    return SizingAction.SWITCH_PROVIDER


def _projected_critical_path_delta(current: CohortStatsV1, latency_delta_seconds: float) -> tuple[float, list[SizingGuardV1]]:
    if current.critical_path_samples == 0:
        return round(latency_delta_seconds, 2), [
            _guard(GuardCode.CRITICAL_PATH_UNKNOWN, GuardSeverity.CAUTION, "Critical-path status is absent; guarding latency conservatively as zero-slack.")
        ]
    if latency_delta_seconds <= 0:
        return (round(latency_delta_seconds, 2) if (current.critical_path_rate or 0.0) > 0 else 0.0), []
    if current.critical_path_rate == 0.0 and current.p10_slack_seconds is not None:
        return round(max(0.0, latency_delta_seconds - current.p10_slack_seconds), 2), []
    return round(latency_delta_seconds, 2), []


def _critical_path_budget_guards(
    cp_delta: float,
    wall_delta: float,
    current_wall: float,
    policy: SizingPolicyV1,
    *,
    enforce_wall_ratio: bool,
) -> list[SizingGuardV1]:
    if cp_delta > policy.max_critical_path_regression_seconds or (
        current_wall > 0 and cp_delta / current_wall > policy.max_critical_path_regression_ratio
    ):
        return [
            _guard(
                GuardCode.CRITICAL_PATH_REGRESSION,
                GuardSeverity.BLOCKER,
                f"Critical-path regression (+{cp_delta:.1f}s) exceeds budget ({policy.max_critical_path_regression_seconds:.0f}s / {policy.max_critical_path_regression_ratio:.0%}).",
                observed=cp_delta,
                threshold=policy.max_critical_path_regression_seconds,
            )
        ]
    if enforce_wall_ratio and current_wall > 0 and wall_delta / current_wall > policy.max_wall_regression_ratio:
        return [
            _guard(
                GuardCode.CRITICAL_PATH_REGRESSION,
                GuardSeverity.BLOCKER,
                f"Worst-case wall slowdown (+{wall_delta:.1f}s, {wall_delta / current_wall:.0%}) exceeds max wall ratio ({policy.max_wall_regression_ratio:.0%}).",
                observed=round(wall_delta / current_wall, 4),
                threshold=policy.max_wall_regression_ratio,
            )
        ]
    return []


def _cost_savings_guards(
    action: SizingAction,
    current_cost: Decimal,
    candidate_cost: Decimal,
    savings_pp: Decimal,
    unrounded_ratio: Fraction | None,
    current_label: str,
    target_label: str,
    break_even: float | None,
    policy: SizingPolicyV1,
) -> list[SizingGuardV1]:
    """Enforce zero-cost baseline, billing price breaks, and P >= min_savings_ratio inclusive on unrounded savings."""
    if action not in {SizingAction.DOWNSIZE, SizingAction.SWITCH_PROVIDER}:
        return []
    if current_cost == 0:
        return [_guard(GuardCode.ZERO_COST_BASELINE, GuardSeverity.BLOCKER, "Current runner is $0/pass; switching yields no dollar savings.", observed=0.0)]
    if savings_pp <= 0:
        suffix = f" (break-even slowdown={break_even}x)" if break_even is not None else ""
        return [
            _guard(
                GuardCode.PRICE_BREAK_ELIMINATES_SAVINGS,
                GuardSeverity.BLOCKER,
                f"Billed cost on {target_label} (${candidate_cost}/pass) does not beat {current_label} (${current_cost}/pass){suffix}.",
                observed=float(savings_pp),
                threshold=float(policy.min_savings_per_pass_usd),
            )
        ]
    # INVARIANT I5 (enforcement point): P >= min_savings_ratio (default 10%) inclusive is checked
    # in exact rational arithmetic on estimated unrounded savings after overhead on the affected job.
    min_ratio = Fraction(Decimal(str(policy.min_savings_ratio)))
    effective_ratio = unrounded_ratio if unrounded_ratio is not None else Fraction(savings_pp) / Fraction(current_cost)
    if effective_ratio < min_ratio or savings_pp < policy.min_savings_per_pass_usd:
        return [
            _guard(
                GuardCode.INSUFFICIENT_SAVINGS,
                GuardSeverity.BLOCKER,
                f"Unrounded savings P={float(effective_ratio):.2%} (${savings_pp}/pass) is below threshold (P>={policy.min_savings_ratio:.0%} inclusive, >=${policy.min_savings_per_pass_usd}/pass).",
                observed=round(float(effective_ratio), 6),
                threshold=policy.min_savings_ratio,
            )
        ]
    return []


def _project_sample_duration(
    sample: JobSizingSampleV1,
    current: RunnerSpecV1,
    target: RunnerSpecV1,
    policy: SizingPolicyV1,
) -> tuple[float, float]:
    """Return ``(expected_wall_s, worst_case_wall_s)`` for moving one sample to ``target``."""
    assert sample.wall_seconds is not None and sample.wall_seconds > 0
    wall, c0, c1 = sample.wall_seconds, current.cores, target.cores
    if c0 is None or c1 is None:
        return wall, wall
    if c1 == c0:
        return wall, wall * (1.05 if target.provider != current.provider else 1.0)

    used_core_s, covered_s, peak = sample.used_core_seconds, sample.covered_cpu_seconds, sample.peak_cores
    if used_core_s is None or covered_s is None or covered_s <= 0:
        return wall, wall

    full_work, avg_c = used_core_s * (wall / covered_s), used_core_s / covered_s
    if c1 > c0:
        if peak is not None and peak >= c0 * policy.upsize_cpu_saturation_ratio and avg_c >= c0 * policy.upsize_avg_cpu_ratio and c0 > 1.0:
            effective_c1 = min(c1, c0 * 2.0)
            parallel_fraction = min(1.0, max(0.0, (avg_c - 1.0) / (c0 - 1.0)))
            speedup = min(effective_c1 / c0, 1.0 / ((1.0 - parallel_fraction) + parallel_fraction * (c0 / effective_c1)))
            return wall / speedup, wall
        return wall, wall

    effective_peak = peak if peak is not None else c0
    _, setup_isolated = _step_setup_profile(sample, policy)
    steps_with_cpu = [s for s in sample.steps if s.avg_cores is not None and s.wall_seconds > 0]
    step_coverage = sum(s.wall_seconds for s in steps_with_cpu) / wall if steps_with_cpu else 0.0

    if step_coverage >= 0.75:
        step_exp = sum(s.wall_seconds * max(0.0, (s.avg_cores or 0.0) / c1 - 1.0) for s in steps_with_cpu)
        if setup_isolated:
            setup_steps = [s for s in steps_with_cpu if s.phase == StepPhase.SETUP]
            work_steps = [s for s in steps_with_cpu if s.phase != StepPhase.SETUP]
            setup_wall = sum(s.wall_seconds for s in setup_steps)
            setup_work = sum(s.wall_seconds * (s.avg_cores or 0.0) for s in setup_steps)
            setup_wc = min(setup_wall, setup_work / effective_peak) * (effective_peak / c1 - 1.0) if effective_peak > c1 else 0.0
            work_wc = sum(s.wall_seconds * max(0.0, (s.avg_cores or 0.0) / c1 - 1.0) for s in work_steps)
            return wall + step_exp, wall + max(step_exp, setup_wc + work_wc)
        bang_bang = min(wall, full_work / effective_peak) * (effective_peak / c1 - 1.0) if effective_peak > c1 else 0.0
        wc_extra = max(step_exp, bang_bang)
        exp_extra = max(step_exp, 0.5 * (step_exp + wc_extra)) if effective_peak > c1 else step_exp
        return wall + exp_extra, wall + wc_extra

    if effective_peak <= c1:
        contention = (full_work / c1) * 0.05 if effective_peak > 0.85 * c1 else 0.0
        return wall, wall + contention

    bang_bang_extra = min(wall, full_work / effective_peak) * (effective_peak / c1 - 1.0)
    avg_extra = wall * max(0.0, avg_c / c1 - 1.0)
    return wall + 0.5 * (avg_extra + bang_bang_extra), wall + max(avg_extra, bang_bang_extra)


def _project_cohort_samples(
    current: CohortStatsV1,
    passes: Sequence[JobSizingSampleV1],
    target: RunnerSpecV1,
    policy: SizingPolicyV1,
) -> tuple[CandidateEvaluationV1, Fraction | None, bool]:
    """Return a draft CandidateEvaluationV1 populated with per-sample projected duration and cost tradeoffs."""
    exp_walls: list[float] = []
    wc_walls: list[float] = []
    exp_costs: list[Decimal] = []
    wc_costs: list[Decimal] = []
    cur_unrounded: list[Fraction] = []
    wc_unrounded: list[Fraction] = []
    cur_costs: list[Decimal] = []
    cliff_hits = 0

    for sample in passes:
        assert sample.wall_seconds is not None
        exp_w, wc_w = _project_sample_duration(sample, current.runner, target, policy)
        exp_walls.append(exp_w)
        wc_walls.append(wc_w)
        if target.billing_unit == BillingUnit.PER_MINUTE and math.ceil(wc_w / 60.0) > math.ceil(sample.wall_seconds / 60.0):
            cliff_hits += 1
        c_cur = sample.effective_cost_usd or charge_runner_spec(current.runner, sample.wall_seconds)
        c_exp, c_wc = charge_runner_spec(target, exp_w), charge_runner_spec(target, wc_w)
        u_cur = unrounded_cost_fraction(current.runner, sample.billed_seconds or sample.wall_seconds)
        u_wc = unrounded_cost_fraction(target, wc_w)
        if c_cur is not None and c_exp is not None and c_wc is not None:
            cur_costs.append(c_cur)
            exp_costs.append(c_exp)
            wc_costs.append(c_wc)
        if u_cur is not None and u_wc is not None:
            cur_unrounded.append(u_cur)
            wc_unrounded.append(u_wc)

    exp_med = round(statistics.median(exp_walls), 2) if exp_walls else None
    wc_med = round(statistics.median(wc_walls), 2) if wc_walls else None
    exp_delta = round(exp_med - current.median_wall_seconds, 2) if exp_med is not None and current.median_wall_seconds is not None else None
    wc_delta = round(wc_med - current.median_wall_seconds, 2) if wc_med is not None and current.median_wall_seconds is not None else None
    cliff_share = round(cliff_hits / len(passes), 4) if passes and target.billing_unit == BillingUnit.PER_MINUTE else None
    action = _action_for_transition(current.runner, target)
    break_even = _break_even_multiplier(current.runner, target)

    cur_cost_pp = current.effective_cost_per_pass_usd
    if not passes or len(cur_costs) != len(passes) or cur_cost_pp is None:
        draft = CandidateEvaluationV1(
            target=target, action=action, evidence_tier=EvidenceTier.CANDIDATE, confidence=DecisionConfidence.LOW,
            eligible=False, expected_wall_seconds=exp_med, worst_case_wall_seconds=wc_med,
            expected_wall_delta_seconds=exp_delta, worst_case_wall_delta_seconds=wc_delta,
            current_cost_per_pass_usd=cur_cost_pp, break_even_slowdown_multiplier=break_even, rounding_cliff_share=cliff_share,
        )
        return draft, None, False

    retry_mult = (
        cur_cost_pp / current.median_pass_cost_usd
        if current.median_pass_cost_usd is not None and current.median_pass_cost_usd > 0
        else Decimal(1)
    )
    exp_pp = _quantize_usd((sum(exp_costs, start=Decimal(0)) / Decimal(len(passes))) * retry_mult)
    wc_pp = _quantize_usd((sum(wc_costs, start=Decimal(0)) / Decimal(len(passes))) * retry_mult)
    exp_sav, cons_sav = _quantize_usd(cur_cost_pp - exp_pp), _quantize_usd(cur_cost_pp - wc_pp)

    unrounded_ratio: Fraction | None = None
    if len(cur_unrounded) == len(passes) and len(wc_unrounded) == len(passes):
        cur_u_sum = sum(cur_unrounded, start=Fraction(0))
        if cur_u_sum > 0:
            unrounded_ratio = (cur_u_sum - sum(wc_unrounded, start=Fraction(0))) / cur_u_sum

    draft = CandidateEvaluationV1(
        target=target, action=action, evidence_tier=EvidenceTier.CANDIDATE, confidence=DecisionConfidence.LOW,
        eligible=False, expected_wall_seconds=exp_med, worst_case_wall_seconds=wc_med,
        expected_wall_delta_seconds=exp_delta, worst_case_wall_delta_seconds=wc_delta,
        current_cost_per_pass_usd=cur_cost_pp, expected_cost_per_pass_usd=exp_pp, worst_case_cost_per_pass_usd=wc_pp,
        expected_savings_per_pass_usd=exp_sav, conservative_savings_per_pass_usd=cons_sav,
        estimated_unrounded_savings_ratio=float(unrounded_ratio) if unrounded_ratio is not None else None,
        expected_savings_ratio=round(float(exp_sav / cur_cost_pp), 4) if cur_cost_pp > 0 else 0.0,
        conservative_savings_ratio=round(float(cons_sav / cur_cost_pp), 4) if cur_cost_pp > 0 else 0.0,
        expected_window_savings_usd=_quantize_usd(exp_sav * Decimal(len(passes))),
        conservative_window_savings_usd=_quantize_usd(cons_sav * Decimal(len(passes))),
        break_even_slowdown_multiplier=break_even, rounding_cliff_share=cliff_share,
    )
    return draft, unrounded_ratio, True


def _comparative_unrounded_ratio(
    current: CohortStatsV1,
    target_cohort: CohortStatsV1,
    current_samples: Sequence[JobSizingSampleV1],
    target_samples: Sequence[JobSizingSampleV1],
) -> Fraction | None:
    def _cohort_unrounded_per_pass(spec: RunnerSpecV1, samples: Sequence[JobSizingSampleV1], passes: int) -> Fraction | None:
        if passes <= 0 or not samples:
            return None
        timed = [s for s in samples if s.conclusion != "skipped" and s.wall_seconds is not None and s.wall_seconds > 0]
        parts = [unrounded_cost_fraction(spec, s.billed_seconds or s.wall_seconds or 0.0) for s in timed]
        if not timed or any(p is None for p in parts):
            return None
        return sum((p for p in parts if p is not None), start=Fraction(0)) / passes

    cur_u = _cohort_unrounded_per_pass(current.runner, current_samples, current.completed_passes)
    tgt_u = _cohort_unrounded_per_pass(target_cohort.runner, target_samples, target_cohort.completed_passes)
    if cur_u is not None and tgt_u is not None and cur_u > 0:
        return (cur_u - tgt_u) / cur_u
    if (
        current.effective_unrounded_cost_per_pass_usd is not None
        and target_cohort.effective_unrounded_cost_per_pass_usd is not None
        and current.effective_unrounded_cost_per_pass_usd > 0
    ):
        return (
            Fraction(current.effective_unrounded_cost_per_pass_usd) - Fraction(target_cohort.effective_unrounded_cost_per_pass_usd)
        ) / Fraction(current.effective_unrounded_cost_per_pass_usd)
    return None


def _comparative_reliability_guards(current: CohortStatsV1, target: CohortStatsV1, policy: SizingPolicyV1) -> list[SizingGuardV1]:
    guards: list[SizingGuardV1] = []
    if current.completed_passes < policy.min_comparative_samples or target.completed_passes < policy.min_comparative_samples:
        guards.append(
            _guard(
                GuardCode.TARGET_OBSERVATIONS_SPARSE,
                GuardSeverity.BLOCKER,
                f"Comparative proof needs >= {policy.min_comparative_samples} passing runs on both runners (current={current.completed_passes}, target={target.completed_passes}).",
                observed=float(min(current.completed_passes, target.completed_passes)),
                threshold=float(policy.min_comparative_samples),
            )
        )
    if WorkloadScope.UNKNOWN in (current.workload_scope, target.workload_scope):
        guards.append(_guard(GuardCode.UNKNOWN_WORKLOAD_SCOPE, GuardSeverity.BLOCKER, "Cannot verify comparable workload scope."))
    if WorkloadScope.SELECTED in (current.workload_scope, target.workload_scope):
        guards.append(_guard(GuardCode.SELECTIVE_ONLY_COHORT, GuardSeverity.BLOCKER, "Selective runs cannot establish full-suite savings."))
    if target.memory_kills > 0:
        guards.append(_guard(GuardCode.OOM_KILLS_OBSERVED, GuardSeverity.BLOCKER, f"Target runner observed {target.memory_kills} OOM kill(s).", observed=float(target.memory_kills), threshold=0.0))
    if current.pass_rate is not None and target.pass_rate is not None and target.pass_rate < current.pass_rate - policy.max_failure_rate_regression:
        guards.append(_guard(GuardCode.FAILURE_RATE_REGRESSION, GuardSeverity.BLOCKER, f"Target pass rate ({target.pass_rate:.1%}) regressed below current ({current.pass_rate:.1%}).", observed=target.pass_rate, threshold=round(current.pass_rate - policy.max_failure_rate_regression, 4)))
    if current.retry_rate is not None and target.retry_rate is not None and target.retry_rate > current.retry_rate + policy.max_failure_rate_regression:
        guards.append(_guard(GuardCode.FAILURE_RATE_REGRESSION, GuardSeverity.BLOCKER, f"Target retry rate ({target.retry_rate:.1%}) exceeded current ({current.retry_rate:.1%}).", observed=target.retry_rate, threshold=round(current.retry_rate + policy.max_failure_rate_regression, 4)))
    return guards


def _evaluate_comparative(
    current: CohortStatsV1,
    target_cohort: CohortStatsV1,
    policy: SizingPolicyV1,
    *,
    current_samples: Sequence[JobSizingSampleV1] = (),
    target_samples: Sequence[JobSizingSampleV1] = (),
) -> CandidateEvaluationV1:
    """Evaluate a target runner that has direct historical runs for the same job."""
    target = target_cohort.runner
    action = _action_for_transition(current.runner, target)
    guards = _comparative_reliability_guards(current, target_cohort, policy)
    if current.memory_kills and action != SizingAction.UPSIZE:
        guards.append(_guard(GuardCode.OOM_KILLS_OBSERVED, GuardSeverity.BLOCKER,
                             "Current runner observed an OOM kill. Only larger runners are eligible."))

    wall_delta = round(target_cohort.median_wall_seconds - current.median_wall_seconds, 2) if target_cohort.median_wall_seconds is not None and current.median_wall_seconds is not None else None
    queue_delta = round(target_cohort.median_queue_seconds - current.median_queue_seconds, 2) if target_cohort.median_queue_seconds is not None and current.median_queue_seconds is not None else None
    cp_delta: float | None = None
    if wall_delta is not None:
        cp_delta, cp_guards = _projected_critical_path_delta(current, wall_delta + max(0.0, queue_delta or 0.0))
        guards.extend(cp_guards)
        if queue_delta is not None and queue_delta > policy.max_critical_path_regression_seconds and cp_delta > 0:
            guards.append(_guard(GuardCode.QUEUE_REGRESSION, GuardSeverity.BLOCKER, f"Target added +{queue_delta:.1f}s median queue wait on critical path.", observed=queue_delta, threshold=policy.max_critical_path_regression_seconds))
        guards.extend(_critical_path_budget_guards(cp_delta, wall_delta, current.median_wall_seconds or 0.0, policy, enforce_wall_ratio=False))

    cur_cost, tgt_cost = current.effective_cost_per_pass_usd, target_cohort.effective_cost_per_pass_usd
    break_even = _break_even_multiplier(current.runner, target)
    savings_pp = savings_ratio = window_savings = unrounded_ratio = None
    if cur_cost is None or tgt_cost is None:
        guards.append(_guard(GuardCode.UNPRICED_RUNNER, GuardSeverity.BLOCKER, "Cannot prove cost tradeoff without complete pricing on both cohorts."))
    else:
        savings_pp = _quantize_usd(cur_cost - tgt_cost)
        savings_ratio = round(float(savings_pp / cur_cost), 4) if cur_cost > 0 else 0.0
        window_savings = _quantize_usd(savings_pp * Decimal(current.completed_passes))
        unrounded_ratio = _comparative_unrounded_ratio(current, target_cohort, current_samples, target_samples)
        guards.extend(_cost_savings_guards(action, cur_cost, tgt_cost, savings_pp, unrounded_ratio, current.runner.runner_label, target.runner_label, break_even, policy))
        oom_fix = action == SizingAction.UPSIZE and current.memory_kills > 0 and target_cohort.memory_kills == 0
        speedup_win = action == SizingAction.UPSIZE and cp_delta is not None and -cp_delta >= policy.min_upsize_critical_path_savings_seconds
        if action == SizingAction.UPSIZE and not oom_fix and not speedup_win and savings_pp <= 0:
            guards.append(_guard(GuardCode.INSUFFICIENT_SAVINGS, GuardSeverity.BLOCKER, "Larger runner did not fix OOM kills, meet critical-path threshold, or reduce cost."))

    has_blocker = any(g.severity == GuardSeverity.BLOCKER for g in guards)
    tier = EvidenceTier.INSUFFICIENT if has_blocker else EvidenceTier.PROVEN
    return CandidateEvaluationV1(
        target=target, action=action, evidence_tier=tier, confidence=DecisionConfidence.HIGH if not has_blocker else DecisionConfidence.LOW,
        eligible=not has_blocker, comparative_samples=target_cohort.completed_passes,
        expected_wall_seconds=target_cohort.median_wall_seconds, worst_case_wall_seconds=target_cohort.p95_wall_seconds,
        expected_wall_delta_seconds=wall_delta, worst_case_wall_delta_seconds=wall_delta, queue_delta_seconds=queue_delta,
        projected_critical_path_delta_seconds=cp_delta, current_cost_per_pass_usd=cur_cost,
        expected_cost_per_pass_usd=tgt_cost, worst_case_cost_per_pass_usd=tgt_cost,
        expected_savings_per_pass_usd=savings_pp, conservative_savings_per_pass_usd=savings_pp,
        estimated_unrounded_savings_ratio=float(unrounded_ratio) if unrounded_ratio is not None else None,
        expected_savings_ratio=savings_ratio, conservative_savings_ratio=savings_ratio,
        expected_window_savings_usd=window_savings, conservative_window_savings_usd=window_savings,
        break_even_slowdown_multiplier=break_even, guards=guards,
    )


def _baseline_evidence_guards(
    current: CohortStatsV1,
    scope_guards: Sequence[SizingGuardV1],
    policy: SizingPolicyV1,
    *,
    require_min_samples: bool = True,
    needs_cpu: bool,
    needs_peak_cpu: bool,
    needs_memory: bool,
) -> list[SizingGuardV1]:
    guards = list(scope_guards)
    if require_min_samples and current.completed_passes < policy.min_samples:
        guards.append(_guard(GuardCode.SPARSE_SAMPLES, GuardSeverity.BLOCKER, f"Only {current.completed_passes} passing runs; need >= {policy.min_samples}.", observed=float(current.completed_passes), threshold=float(policy.min_samples)))
    if current.occupancy_samples > 0 and current.cpu_samples == 0 and needs_cpu:
        guards.append(_guard(GuardCode.OCCUPANCY_NOT_CPU, GuardSeverity.BLOCKER, "Shard slot occupancy was measured without CPU telemetry and cannot prove CPU headroom.", observed=current.median_slot_occupancy))
    if needs_cpu:
        cpu_share = current.cpu_samples / current.completed_passes if current.completed_passes > 0 else 0.0
        if current.cpu_samples == 0 or cpu_share < policy.min_cpu_sample_share:
            guards.append(_guard(GuardCode.MISSING_CPU_TELEMETRY, GuardSeverity.BLOCKER, f"CPU telemetry covers {current.cpu_samples}/{current.completed_passes} passes (need >= {policy.min_cpu_sample_share:.0%}).", observed=round(cpu_share, 4), threshold=policy.min_cpu_sample_share))
        elif current.median_cpu_coverage is None or current.median_cpu_coverage < policy.min_cpu_coverage:
            guards.append(_guard(GuardCode.LOW_CPU_COVERAGE, GuardSeverity.BLOCKER, f"Median CPU coverage is {current.median_cpu_coverage or 0.0:.0%}; unobserved intervals are not idle (need >= {policy.min_cpu_coverage:.0%}).", observed=current.median_cpu_coverage or 0.0, threshold=policy.min_cpu_coverage))
    if needs_peak_cpu and policy.require_peak_cpu_for_downsize:
        peak_share = current.peak_cpu_samples / current.completed_passes if current.completed_passes > 0 else 0.0
        if current.peak_cpu_samples == 0 or peak_share < policy.min_cpu_sample_share:
            guards.append(_guard(GuardCode.MISSING_PEAK_CPU, GuardSeverity.BLOCKER, f"Peak CPU covers {current.peak_cpu_samples}/{current.completed_passes} runs; average CPU hides bursts.", observed=round(peak_share, 4), threshold=policy.min_cpu_sample_share))
    if needs_memory and policy.require_memory_for_downsize:
        mem_share = current.memory_samples / current.total_attempts if current.total_attempts > 0 else 0.0
        if current.memory_samples == 0 or mem_share < policy.min_memory_sample_share:
            guards.append(_guard(GuardCode.MISSING_MEMORY_TELEMETRY, GuardSeverity.BLOCKER, f"Peak memory covers {current.memory_samples}/{current.total_attempts} attempts; shrinking RAM is blocked.", observed=round(mem_share, 4), threshold=policy.min_memory_sample_share))
    return guards


def _memory_and_stability_guards(
    current: CohortStatsV1,
    target: RunnerSpecV1,
    action: SizingAction,
    policy: SizingPolicyV1,
) -> list[SizingGuardV1]:
    guards: list[SizingGuardV1] = []
    if current.memory_kills > 0:
        if action == SizingAction.UPSIZE:
            guards.append(_guard(GuardCode.OOM_KILLS_OBSERVED, GuardSeverity.INFO, f"Upsize addresses {current.memory_kills} OOM kill(s) on {current.runner.runner_label}.", observed=float(current.memory_kills), threshold=0.0))
            if current.runner.memory_limit_bytes and target.memory_limit_bytes and target.memory_limit_bytes <= current.runner.memory_limit_bytes:
                guards.append(_guard(GuardCode.MEMORY_HEADROOM_INSUFFICIENT, GuardSeverity.BLOCKER, "Target does not provide more memory than the OOM-killed runner."))
        else:
            guards.append(_guard(GuardCode.OOM_KILLS_OBSERVED, GuardSeverity.BLOCKER, f"Observed {current.memory_kills} OOM kill(s); downsizing is blocked.", observed=float(current.memory_kills), threshold=0.0))
    if action == SizingAction.DOWNSIZE:
        if current.retry_rate is not None and current.retry_rate > policy.max_retry_rate_for_downsize:
            guards.append(_guard(GuardCode.UNSTABLE_JOB_RETRIES, GuardSeverity.BLOCKER, f"Retry rate ({current.retry_rate:.1%}) exceeds {policy.max_retry_rate_for_downsize:.0%}.", observed=current.retry_rate, threshold=policy.max_retry_rate_for_downsize))
        if current.pass_rate is not None and current.pass_rate < policy.min_pass_rate_for_downsize:
            guards.append(_guard(GuardCode.UNSTABLE_JOB_RETRIES, GuardSeverity.BLOCKER, f"Pass rate ({current.pass_rate:.1%}) is below {policy.min_pass_rate_for_downsize:.0%}.", observed=current.pass_rate, threshold=policy.min_pass_rate_for_downsize))
    if current.max_memory_peak_bytes is not None and target.memory_limit_bytes:
        ratio = current.max_memory_peak_bytes / target.memory_limit_bytes
        if ratio > policy.memory_headroom_ratio:
            guards.append(_guard(GuardCode.MEMORY_HEADROOM_INSUFFICIENT, GuardSeverity.BLOCKER, f"Max peak memory ({current.max_memory_peak_bytes:,} B) uses {ratio:.0%} of {target.runner_label}'s limit (max {policy.memory_headroom_ratio:.0%}).", observed=round(ratio, 4), threshold=policy.memory_headroom_ratio))
    return guards


def _workload_context_guards(
    current: CohortStatsV1,
    target: RunnerSpecV1,
    action: SizingAction,
    policy: SizingPolicyV1,
) -> tuple[list[SizingGuardV1], bool]:
    guards: list[SizingGuardV1] = []
    if action == SizingAction.DOWNSIZE and current.max_configured_shards is not None and target.cores is not None and target.cores < current.max_configured_shards:
        oversubscribed = current.p95_peak_cores is not None and current.p95_peak_cores > target.cores
        guards.append(_guard(GuardCode.SHARDS_EXCEED_TARGET_CORES, GuardSeverity.BLOCKER if oversubscribed else GuardSeverity.CAUTION, f"Job runs {current.max_configured_shards} local shards on {target.cores:g} target cores.", observed=float(current.max_configured_shards), threshold=target.cores))
    queue_dominant = False
    if current.median_queue_seconds is not None and current.median_wall_seconds is not None and (current.median_queue_seconds + current.median_wall_seconds) > 0:
        q_share = current.median_queue_seconds / (current.median_queue_seconds + current.median_wall_seconds)
        if q_share >= policy.queue_dominant_share:
            queue_dominant = True
            guards.append(_guard(GuardCode.QUEUE_TIME_DOMINANT, GuardSeverity.INFO, f"Queue wait is {q_share:.0%} of total latency ({current.median_queue_seconds:.1f}s queue vs {current.median_wall_seconds:.1f}s wall).", observed=round(q_share, 4), threshold=policy.queue_dominant_share))
    if current.setup_peak_isolated and action == SizingAction.DOWNSIZE:
        guards.append(_guard(GuardCode.SETUP_PEAK_ISOLATED, GuardSeverity.INFO, "Explicit step phases isolate peak CPU to brief setup; work phase is projected independently.", observed=current.median_setup_wall_share, threshold=policy.setup_peak_max_wall_share))
    return guards, queue_dominant


def _upsize_eligibility_guards(current: CohortStatsV1, cp_delta: float | None, queue_dominant: bool, policy: SizingPolicyV1) -> list[SizingGuardV1]:
    mem_high = (
        current.max_memory_peak_bytes is not None
        and current.runner.memory_limit_bytes
        and current.max_memory_peak_bytes / current.runner.memory_limit_bytes >= policy.high_memory_pressure_ratio
    )
    if mem_high:
        return [_guard(GuardCode.MEMORY_PRESSURE_HIGH, GuardSeverity.INFO, "Peak memory approaches current runner RAM ceiling; upsize adds headroom.")]
    cpu_sat = (
        current.runner.cores is not None
        and current.p95_peak_cores is not None
        and current.median_avg_cores is not None
        and current.p95_peak_cores >= current.runner.cores * policy.upsize_cpu_saturation_ratio
        and current.median_avg_cores >= current.runner.cores * policy.upsize_avg_cpu_ratio
    )
    cp_gain = -(cp_delta or 0.0)
    if cpu_sat and cp_gain >= policy.min_upsize_critical_path_savings_seconds and not queue_dominant:
        return []
    return [_guard(GuardCode.INSUFFICIENT_SAVINGS, GuardSeverity.BLOCKER, f"Upsizing requires OOM/high-memory pressure or CPU saturation saving >= {policy.min_upsize_critical_path_savings_seconds:.0f}s on critical path.", observed=cp_gain, threshold=policy.min_upsize_critical_path_savings_seconds)]


def _evaluate_modelled(
    current: CohortStatsV1,
    passes: Sequence[JobSizingSampleV1],
    target: RunnerSpecV1,
    scope_guards: Sequence[SizingGuardV1],
    policy: SizingPolicyV1,
) -> CandidateEvaluationV1:
    """Evaluate a target runner from single-runner history (always <= CANDIDATE, never PROVEN)."""
    action = _action_for_transition(current.runner, target)
    is_downsize, is_upsize = action == SizingAction.DOWNSIZE, action == SizingAction.UPSIZE
    shrinks_ram = bool(current.runner.memory_limit_bytes and target.memory_limit_bytes and target.memory_limit_bytes < current.runner.memory_limit_bytes)
    oom_driven = is_upsize and current.memory_kills > 0

    guards = _baseline_evidence_guards(
        current, [] if oom_driven else scope_guards, policy,
        require_min_samples=not oom_driven, needs_cpu=(not oom_driven) and (current.runner.cores != target.cores),
        needs_peak_cpu=is_downsize and current.runner.cores != target.cores, needs_memory=shrinks_ram,
    )
    if target.provider != current.runner.provider and not policy.allow_cross_provider:
        guards.append(_guard(GuardCode.CROSS_PROVIDER_DISALLOWED, GuardSeverity.BLOCKER, "Cross-provider modelled candidates require allow_cross_provider=True or observed runs."))
    guards.extend(_memory_and_stability_guards(current, target, action, policy))
    ctx_guards, queue_dominant = _workload_context_guards(current, target, action, policy)
    guards.extend(ctx_guards)

    draft, unrounded_ratio, pricing_complete = _project_cohort_samples(current, passes, target, policy)
    cp_delta: float | None = None
    if draft.worst_case_wall_delta_seconds is not None:
        cp_delta, cp_guards = _projected_critical_path_delta(
            current, draft.worst_case_wall_delta_seconds if is_downsize else (draft.expected_wall_delta_seconds or 0.0)
        )
        guards.extend(cp_guards)
        if is_downsize:
            guards.extend(_critical_path_budget_guards(cp_delta, draft.worst_case_wall_delta_seconds, current.median_wall_seconds or 0.0, policy, enforce_wall_ratio=True))
            if current.median_setup_wall_share is not None and current.median_setup_wall_share >= policy.setup_dominated_wall_share and draft.worst_case_wall_delta_seconds > policy.max_critical_path_regression_seconds:
                guards.append(_guard(GuardCode.SETUP_DOMINATED, GuardSeverity.BLOCKER, f"Explicit setup phase is {current.median_setup_wall_share:.0%} of wall time and would regress +{draft.worst_case_wall_delta_seconds:.1f}s.", observed=current.median_setup_wall_share, threshold=policy.setup_dominated_wall_share))

    if not pricing_complete:
        if not oom_driven:
            guards.append(_guard(GuardCode.UNPRICED_RUNNER, GuardSeverity.BLOCKER, f"Missing pricing rate for {current.runner.runner_label} or {target.runner_label}."))
    else:
        assert current.effective_cost_per_pass_usd is not None and draft.worst_case_cost_per_pass_usd is not None and draft.conservative_savings_per_pass_usd is not None
        if draft.rounding_cliff_share and is_downsize:
            guards.append(_guard(GuardCode.MINUTE_ROUNDING_CLIFF, GuardSeverity.CAUTION, f"{draft.rounding_cliff_share:.0%} of runs cross a 60s billing boundary on {target.runner_label}.", observed=draft.rounding_cliff_share))
        guards.extend(_cost_savings_guards(action, current.effective_cost_per_pass_usd, draft.worst_case_cost_per_pass_usd, draft.conservative_savings_per_pass_usd, unrounded_ratio, current.runner.runner_label, target.runner_label, draft.break_even_slowdown_multiplier, policy))
        if is_upsize and not oom_driven:
            guards.extend(_upsize_eligibility_guards(current, cp_delta, queue_dominant, policy))

    has_blocker = any(g.severity == GuardSeverity.BLOCKER for g in guards)
    has_insuff = any(g.severity == GuardSeverity.BLOCKER and g.code in _INSUFFICIENCY_CODES for g in guards)
    has_caution = any(g.severity == GuardSeverity.CAUTION for g in guards)
    # INVARIANT I1 & I2 (enforcement point): Single-runner models NEVER claim PROVEN and NEVER downsize on insufficiency.
    return draft.model_copy(
        update={
            "evidence_tier": EvidenceTier.INSUFFICIENT if has_insuff else EvidenceTier.CANDIDATE,
            "confidence": DecisionConfidence.LOW if has_blocker else (DecisionConfidence.MEDIUM if has_caution else DecisionConfidence.HIGH),
            "eligible": not has_blocker,
            "projected_critical_path_delta_seconds": cp_delta,
            "guards": guards,
        }
    )


def _select_best_candidate(current: CohortStatsV1, evaluations: Sequence[CandidateEvaluationV1]) -> CandidateEvaluationV1 | None:
    eligible = [ev for ev in evaluations if ev.eligible]
    if not eligible:
        return None
    if current.memory_kills > 0:
        if oom_upsizes := [ev for ev in eligible if ev.action == SizingAction.UPSIZE]:
            return min(oom_upsizes, key=lambda ev: (ev.evidence_tier != EvidenceTier.PROVEN, ev.target.memory_limit_bytes or float("inf"), ev.target.cores or float("inf"), ev.target.runner_label))
    if proven := [ev for ev in eligible if ev.evidence_tier == EvidenceTier.PROVEN]:
        return max(proven, key=lambda ev: (ev.conservative_window_savings_usd or Decimal(0), -(ev.projected_critical_path_delta_seconds or 0.0), -(ev.target.cores or 0.0), ev.target.runner_label))
    if cost_cands := [ev for ev in eligible if ev.action in {SizingAction.DOWNSIZE, SizingAction.SWITCH_PROVIDER}]:
        return max(cost_cands, key=lambda ev: (ev.conservative_window_savings_usd or Decimal(0), -(ev.projected_critical_path_delta_seconds or 0.0), ev.confidence == DecisionConfidence.HIGH, ev.target.runner_label))
    if upsizes := [ev for ev in eligible if ev.action == SizingAction.UPSIZE]:
        return min(upsizes, key=lambda ev: (ev.target.cores or float("inf"), ev.projected_critical_path_delta_seconds or 0.0, ev.target.runner_label))
    return None


def _build_decision(
    repository: str,
    workflow_name: str,
    job_name: str,
    job_fam: str,
    *,
    action: SizingAction,
    evidence_tier: EvidenceTier,
    confidence: DecisionConfidence,
    current_stats: CohortStatsV1,
    recommended: CandidateEvaluationV1 | None,
    candidates: list[CandidateEvaluationV1],
    alt_cohorts: list[CohortStatsV1],
    guards: list[SizingGuardV1],
) -> SizingDecisionV1:
    outcome = SizingOutcomeV1(
        repository=repository,
        workflow_name=workflow_name,
        job_name=job_name,
        job_family=job_fam,
        action=action,
        evidence_tier=evidence_tier,
        confidence=confidence,
        current_runner=current_stats.runner.runner_label,
        target_runner=recommended.target.runner_label if recommended is not None else None,
        sample_count=current_stats.completed_passes,
        comparative_samples=recommended.comparative_samples if recommended is not None else 0,
        current_cost_per_pass_usd=current_stats.effective_cost_per_pass_usd,
        target_cost_per_pass_usd=recommended.worst_case_cost_per_pass_usd if recommended is not None else None,
        estimated_unrounded_savings_ratio=recommended.estimated_unrounded_savings_ratio if recommended is not None else None,
        savings_per_pass_usd=recommended.conservative_savings_per_pass_usd if recommended is not None else None,
        window_savings_usd=recommended.conservative_window_savings_usd if recommended is not None else None,
        wall_delta_seconds=recommended.worst_case_wall_delta_seconds if recommended is not None else None,
        critical_path_delta_seconds=recommended.projected_critical_path_delta_seconds if recommended is not None else None,
        blocker_codes=[g.code for g in guards if g.severity == GuardSeverity.BLOCKER],
        caution_codes=[g.code for g in guards if g.severity == GuardSeverity.CAUTION],
    )
    return SizingDecisionV1(
        outcome=outcome,
        current=current_stats,
        recommended=recommended,
        candidates=candidates,
        observed_alternative_cohorts=alt_cohorts,
        guards=guards,
    )


def _fallback_decision(
    repository: str,
    workflow_name: str,
    job_name: str,
    job_fam: str,
    current_stats: CohortStatsV1,
    evaluations: list[CandidateEvaluationV1],
    alt_cohorts: list[CohortStatsV1],
    scope_guards: Sequence[SizingGuardV1],
    policy: SizingPolicyV1,
) -> SizingDecisionV1:
    baseline_guards = _baseline_evidence_guards(current_stats, scope_guards, policy, needs_cpu=True, needs_peak_cpu=True, needs_memory=True)
    if current_stats.effective_cost_per_pass_usd is None:
        baseline_guards.append(_guard(GuardCode.UNPRICED_RUNNER, GuardSeverity.BLOCKER, f"Current runner {current_stats.runner.runner_label} has no resolved pricing rate."))
    if current_stats.memory_kills > 0:
        baseline_guards.append(_guard(GuardCode.OOM_KILLS_OBSERVED, GuardSeverity.BLOCKER, f"Observed {current_stats.memory_kills} OOM kill(s), but no larger candidate runner is configured.", observed=float(current_stats.memory_kills), threshold=0.0))
    if any(g.severity == GuardSeverity.BLOCKER for g in baseline_guards):
        return _build_decision(repository, workflow_name, job_name, job_fam, action=SizingAction.HOLD, evidence_tier=EvidenceTier.INSUFFICIENT, confidence=DecisionConfidence.LOW, current_stats=current_stats, recommended=None, candidates=evaluations, alt_cohorts=alt_cohorts, guards=baseline_guards)
    keep_tier = EvidenceTier.PROVEN if any(ev.evidence_tier == EvidenceTier.PROVEN for ev in evaluations) else EvidenceTier.CANDIDATE
    return _build_decision(repository, workflow_name, job_name, job_fam, action=SizingAction.KEEP, evidence_tier=keep_tier, confidence=DecisionConfidence.HIGH, current_stats=current_stats, recommended=None, candidates=evaluations, alt_cohorts=alt_cohorts, guards=baseline_guards)


def _decide_job(
    repository: str,
    workflow_name: str,
    job_name: str,
    job_samples: Sequence[JobSizingSampleV1],
    *,
    policy: SizingPolicyV1,
    rates: Sequence[RunnerSkuRateV1],
    pricing_plugins: tuple[str, ...],
    extra_candidates: Sequence[RunnerSpecV1],
) -> SizingDecisionV1:
    by_runner: dict[str, tuple[RunnerSpecV1, list[JobSizingSampleV1]]] = {}
    for sample in job_samples:
        spec = _resolve_sample_spec(sample, rates=rates, pricing_plugins=pricing_plugins)
        by_runner.setdefault(spec.runner_label, (spec, []))[1].append(sample)

    current_label = max(by_runner, key=lambda lbl: (max(_sample_timestamp(s) for s in by_runner[lbl][1]), len(by_runner[lbl][1]), lbl))
    current_spec, current_raw = by_runner[current_label]
    scope, current_scoped, scope_guards = _select_comparable_scope(current_raw)
    current_stats = _summarize_cohort(current_spec, scope, current_scoped, policy, all_attempts=current_raw)
    current_passes = [s for s in current_scoped if _sample_is_pass(s)]

    alt_cohorts: dict[str, CohortStatsV1] = {}
    alt_scoped_by_label: dict[str, list[JobSizingSampleV1]] = {}
    for label, (spec, alt_samples) in sorted(by_runner.items()):
        if label != current_label:
            alt_scope, alt_scoped, _ = _select_comparable_scope(alt_samples)
            alt_cohorts[label] = _summarize_cohort(spec, alt_scope, alt_scoped, policy, all_attempts=alt_samples)
            alt_scoped_by_label[label] = alt_scoped

    privacy_values = {s.repository_private for s in job_samples if s.repository_private is not None}
    candidates = candidate_runners_for(
        current_spec, rates=rates, observed_alternatives=[c.runner for c in alt_cohorts.values()],
        repository_private=next(iter(privacy_values)) if len(privacy_values) == 1 else None,
        allow_cross_provider=policy.allow_cross_provider, allow_jog_max=policy.allow_jog_max, extra_candidates=extra_candidates,
    )

    evaluations: list[CandidateEvaluationV1] = []
    for target in candidates:
        alt = alt_cohorts.get(target.runner_label)
        if alt is not None and (alt.memory_kills or alt.completed_passes >= policy.min_comparative_samples):
            evaluations.append(
                _evaluate_comparative(
                    current_stats,
                    alt,
                    policy,
                    current_samples=current_scoped,
                    target_samples=alt_scoped_by_label[target.runner_label],
                )
            )
        else:
            ev = _evaluate_modelled(current_stats, current_passes, target, scope_guards, policy)
            if alt is not None:
                note = _guard(GuardCode.TARGET_OBSERVATIONS_SPARSE, GuardSeverity.INFO, f"Only {alt.completed_passes} passing run(s) on {target.runner_label} (need >= {policy.min_comparative_samples} for proven savings).", observed=float(alt.completed_passes), threshold=float(policy.min_comparative_samples))
                ev = ev.model_copy(update={"comparative_samples": alt.completed_passes, "guards": [*ev.guards, note]})
            evaluations.append(ev)

    job_fam = job_samples[0].job_family
    if (chosen := _select_best_candidate(current_stats, evaluations)) is not None:
        return _build_decision(repository, workflow_name, job_name, job_fam, action=chosen.action, evidence_tier=chosen.evidence_tier, confidence=chosen.confidence, current_stats=current_stats, recommended=chosen, candidates=evaluations, alt_cohorts=list(alt_cohorts.values()), guards=chosen.guards)
    return _fallback_decision(repository, workflow_name, job_name, job_fam, current_stats, evaluations, list(alt_cohorts.values()), scope_guards, policy)


def _opportunity_sort_key(decision: SizingDecisionV1) -> tuple[int, int, Decimal, float, str, str, str]:
    rec = decision.recommended
    assert rec is not None
    out = decision.outcome
    is_oom_fix = out.action == SizingAction.UPSIZE and decision.current.memory_kills > 0
    return (
        0 if is_oom_fix else 1,
        0 if out.evidence_tier == EvidenceTier.PROVEN else 1,
        -(rec.conservative_window_savings_usd or Decimal(0)),
        rec.projected_critical_path_delta_seconds or 0.0,
        out.repository,
        out.workflow_name,
        out.job_name,
    )


def analyze_sizing(
    samples: Iterable[JobSizingSampleV1],
    *,
    policy: SizingPolicyV1 | None = None,
    rates: Sequence[RunnerSkuRateV1] = (),
    pricing_plugins: tuple[str, ...] = ("auto",),
    extra_candidates: Sequence[RunnerSpecV1] = (),
) -> SizingPlanV1:
    """Evaluate historical job samples and produce ranked runner sizing decisions."""
    active_policy = policy or SizingPolicyV1()
    raw_list = list(samples)
    deduped = deduplicate_samples(raw_list)

    by_job: dict[tuple[str, str, str], list[JobSizingSampleV1]] = {}
    for sample in deduped:
        by_job.setdefault((sample.repository, sample.workflow_name, sample.job_name), []).append(sample)

    raw_decisions = [
        _decide_job(repo, wf, job_name, job_samples, policy=active_policy, rates=rates, pricing_plugins=pricing_plugins, extra_candidates=extra_candidates)
        for (repo, wf, job_name), job_samples in sorted(by_job.items())
    ]

    actionable = [d for d in raw_decisions if d.outcome.action in {SizingAction.DOWNSIZE, SizingAction.UPSIZE, SizingAction.SWITCH_PROVIDER}]
    non_actionable = [d for d in raw_decisions if d.outcome.action in {SizingAction.KEEP, SizingAction.HOLD}]
    actionable.sort(key=_opportunity_sort_key)
    ranked_opportunities = [
        decision.model_copy(update={"outcome": decision.outcome.model_copy(update={"rank": idx})})
        for idx, decision in enumerate(actionable, start=1)
    ]
    non_actionable.sort(key=lambda d: (-(d.current.total_observed_cost_usd or Decimal(0)), d.outcome.repository, d.outcome.workflow_name, d.outcome.job_name))
    all_decisions = [*ranked_opportunities, *non_actionable]

    # INVARIANT I3 (enforcement point): Proven savings and candidate savings are kept strictly separate.
    proven_savings = cand_exp_savings = cand_cons_savings = Decimal(0)
    for decision in ranked_opportunities:
        rec = decision.recommended
        assert rec is not None
        if decision.outcome.evidence_tier == EvidenceTier.PROVEN and rec.conservative_window_savings_usd and rec.conservative_window_savings_usd > 0:
            proven_savings += rec.conservative_window_savings_usd
        elif decision.outcome.evidence_tier == EvidenceTier.CANDIDATE:
            if rec.expected_window_savings_usd and rec.expected_window_savings_usd > 0:
                cand_exp_savings += rec.expected_window_savings_usd
            if rec.conservative_window_savings_usd and rec.conservative_window_savings_usd > 0:
                cand_cons_savings += rec.conservative_window_savings_usd

    observed_costs = [d.current.total_observed_cost_usd for d in all_decisions]
    total_observed = _quantize_usd(sum((c for c in observed_costs if c is not None), start=Decimal(0))) if all_decisions and all(c is not None for c in observed_costs) else None

    summary = SizingSummaryV1(
        input_samples=len(raw_list),
        deduplicated_samples=len(deduped),
        jobs_evaluated=len(all_decisions),
        opportunities_count=len(ranked_opportunities),
        proven_opportunities=sum(1 for d in ranked_opportunities if d.outcome.evidence_tier == EvidenceTier.PROVEN),
        candidate_opportunities=sum(1 for d in ranked_opportunities if d.outcome.evidence_tier == EvidenceTier.CANDIDATE),
        oom_upsize_opportunities=sum(1 for d in ranked_opportunities if d.outcome.action == SizingAction.UPSIZE and d.current.memory_kills > 0),
        kept_jobs=sum(1 for d in non_actionable if d.outcome.action == SizingAction.KEEP),
        held_jobs=sum(1 for d in non_actionable if d.outcome.action == SizingAction.HOLD),
        total_observed_cost_usd=total_observed,
        proven_window_savings_usd=_quantize_usd(proven_savings),
        candidate_expected_window_savings_usd=_quantize_usd(cand_exp_savings),
        candidate_conservative_window_savings_usd=_quantize_usd(cand_cons_savings),
    )
    return SizingPlanV1(
        policy=active_policy,
        summary=summary,
        opportunities=ranked_opportunities,
        decisions=all_decisions,
    )


def analyze_reports(
    reports: Iterable[CiObservabilityReportV1],
    *,
    policy: SizingPolicyV1 | None = None,
    rates: Sequence[RunnerSkuRateV1] = (),
    repository_private: bool | None = None,
    pricing_plugins: tuple[str, ...] = ("auto",),
    extra_candidates: Sequence[RunnerSpecV1] = (),
) -> SizingPlanV1:
    """Extract, deduplicate, and evaluate historical runner sizing directly from saved reports."""
    raw_count, samples = extract_reports(reports, rates=rates, repository_private=repository_private, pricing_plugins=pricing_plugins)
    plan = analyze_sizing(samples, policy=policy, rates=rates, pricing_plugins=pricing_plugins, extra_candidates=extra_candidates)
    if plan.summary.input_samples != raw_count:
        plan = plan.model_copy(update={"summary": plan.summary.model_copy(update={"input_samples": raw_count})})
    return plan
