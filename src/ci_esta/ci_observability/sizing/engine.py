"""Historical runner sizing, guard evaluation, tradeoff quantification, and opportunity ranking."""

from __future__ import annotations

import math
import statistics
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal

from ci_esta.ci_observability.models import CiObservabilityReportV1, RunnerSkuRateV1
from ci_esta.ci_observability.sizing.catalog import (
    candidate_runners_for,
    charge_runner_spec,
    resolve_runner_spec,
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
    }
)


@dataclass(frozen=True)
class _CostRollup:
    priced_attempts: int
    authoritative_attempts: int
    total_cost: Decimal | None
    median_pass_cost: Decimal | None
    effective_cost_per_pass: Decimal | None


@dataclass(frozen=True)
class _ProjectedSampleRollup:
    expected_wall_seconds: float | None
    worst_case_wall_seconds: float | None
    expected_wall_delta_seconds: float | None
    worst_case_wall_delta_seconds: float | None
    rounding_cliff_share: float | None
    expected_cost_per_pass_usd: Decimal | None
    worst_case_cost_per_pass_usd: Decimal | None
    expected_savings_per_pass_usd: Decimal | None
    conservative_savings_per_pass_usd: Decimal | None
    expected_savings_ratio: float | None
    conservative_savings_ratio: float | None
    expected_window_savings_usd: Decimal | None
    conservative_window_savings_usd: Decimal | None
    pricing_complete: bool


def _percentile(values: Sequence[float], quantile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, math.ceil(quantile * len(ordered)) - 1))
    return ordered[index]


def _percentile_int(values: Sequence[int], quantile: float) -> int | None:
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
    return (
        sample.status == "completed"
        and sample.conclusion == "success"
        and sample.wall_seconds is not None
        and sample.wall_seconds > 0
    )


def _step_setup_profile(sample: JobSizingSampleV1, policy: SizingPolicyV1) -> tuple[float | None, bool]:
    """Return ``(setup_wall_share, setup_peak_isolated)`` for one completed pass."""
    if not sample.steps:
        return None, False
    total_step_wall = sum(step.wall_seconds for step in sample.steps)
    if total_step_wall <= 0:
        return None, False
    setup_steps = [step for step in sample.steps if step.phase == StepPhase.SETUP]
    work_steps = [step for step in sample.steps if step.phase == StepPhase.WORK]
    setup_share = min(sum(step.wall_seconds for step in setup_steps) / total_step_wall, 1.0)

    setup_cores = [step.avg_cores for step in setup_steps if step.avg_cores is not None and step.wall_seconds > 0]
    work_cores = [step.avg_cores for step in work_steps if step.avg_cores is not None and step.wall_seconds > 0]
    if not setup_cores or not work_cores:
        return setup_share, False

    max_setup, max_work = max(setup_cores), max(work_cores)
    peak_matches_setup = sample.peak_cores is None or max_setup >= 0.70 * sample.peak_cores
    isolated = (
        setup_share <= policy.setup_peak_max_wall_share
        and max_setup > max_work * 1.5
        and peak_matches_setup
    )
    return setup_share, isolated


def _select_comparable_scope(
    samples: Sequence[JobSizingSampleV1],
) -> tuple[WorkloadScope, list[JobSizingSampleV1], list[SizingGuardV1]]:
    """Prevent selective PR runs from diluting full-suite resource requirements."""
    full_samples = [s for s in samples if s.workload_scope == WorkloadScope.FULL]
    selected_samples = [s for s in samples if s.workload_scope == WorkloadScope.SELECTED]
    if full_samples and selected_samples:
        guard = SizingGuardV1(
            code=GuardCode.MIXED_WORKLOAD_SCOPE,
            severity=GuardSeverity.CAUTION,
            detail=(
                f"History mixes {len(full_samples)} full-scope and {len(selected_samples)} selective-scope "
                "attempts; sizing evaluates the full-scope subset so light PR runs cannot mask full demand."
            ),
            observed=float(len(full_samples)),
            threshold=float(len(samples)),
        )
        return WorkloadScope.FULL, full_samples, [guard]
    if selected_samples and not full_samples:
        guard = SizingGuardV1(
            code=GuardCode.SELECTIVE_ONLY_COHORT,
            severity=GuardSeverity.BLOCKER,
            detail=(
                f"All {len(selected_samples)} comparable attempts ran in selective scope; "
                "full-suite CPU and memory headroom is unverified."
            ),
            observed=float(len(selected_samples)),
        )
        return WorkloadScope.SELECTED, selected_samples, [guard]
    return (WorkloadScope.FULL if full_samples else WorkloadScope.UNKNOWN), list(full_samples or samples), []


def _summarize_costs(
    spec: RunnerSpecV1,
    non_skipped: Sequence[JobSizingSampleV1],
    passes: Sequence[JobSizingSampleV1],
) -> _CostRollup:
    timed = [s for s in non_skipped if s.wall_seconds is not None and s.wall_seconds > 0]
    attempt_costs: list[Decimal] = []
    pass_costs: list[Decimal] = []
    authoritative = 0
    for sample in timed:
        cost = sample.effective_cost_usd
        if cost is None and sample.wall_seconds is not None:
            cost = charge_runner_spec(spec, sample.wall_seconds)
        if cost is not None:
            attempt_costs.append(cost)
            if sample.cost_is_authoritative:
                authoritative += 1
            if _sample_is_pass(sample):
                pass_costs.append(cost)
    all_priced = bool(timed) and len(attempt_costs) == len(timed)
    total = _quantize_usd(sum(attempt_costs, start=Decimal(0))) if all_priced else None
    median_pass = _decimal_median(pass_costs) if len(pass_costs) == len(passes) and pass_costs else None
    effective_pp = _quantize_usd(total / Decimal(len(passes))) if total is not None and passes else None
    return _CostRollup(len(attempt_costs), authoritative, total, median_pass, effective_pp)


def _summarize_cohort(
    spec: RunnerSpecV1,
    scope: WorkloadScope,
    samples: Sequence[JobSizingSampleV1],
    policy: SizingPolicyV1,
) -> CohortStatsV1:
    non_skipped = [s for s in samples if s.conclusion != "skipped"]
    passes = [s for s in non_skipped if _sample_is_pass(s)]
    failed = [s for s in non_skipped if s.status == "completed" and s.conclusion in _FAILED_CONCLUSIONS]
    cancelled = [s for s in non_skipped if s.conclusion == "cancelled"]

    attempts_by_run: dict[int, list[JobSizingSampleV1]] = {}
    for sample in non_skipped:
        attempts_by_run.setdefault(sample.run_id, []).append(sample)
    distinct_runs = len(attempts_by_run)
    retried_runs = sum(
        1 for group in attempts_by_run.values() if len(group) > 1 or any(s.run_attempt > 1 for s in group)
    )

    walls = [s.wall_seconds for s in passes if s.wall_seconds is not None]
    queues = [s.queue_seconds for s in passes if s.queue_seconds is not None]
    cpu_pairs = [
        (cov, avg)
        for s in passes
        if (cov := s.cpu_coverage_ratio) is not None and (avg := s.avg_cores) is not None
    ]
    cpu_covs = [cov for cov, _ in cpu_pairs]
    avg_cores_list = [avg for _, avg in cpu_pairs]
    peaks = [s.peak_cores for s in passes if s.peak_cores is not None]
    # Include failed attempts in memory peaks and kills so OOM failures are never dropped.
    mem_peaks = [mem for s in non_skipped if (mem := s.effective_memory_peak_bytes) is not None]
    occupancies = [s.slot_occupancy for s in passes if s.slot_occupancy is not None]
    shard_counts = [s.configured_shards for s in passes if s.configured_shards is not None]

    setup_profiles = [_step_setup_profile(s, policy) for s in passes]
    setup_shares = [share for share, _ in setup_profiles if share is not None]
    step_cpu_samples = sum(1 for s in passes if any(step.avg_cores is not None for step in s.steps))
    isolated_count = sum(1 for s, (_, iso) in zip(passes, setup_profiles, strict=True) if iso and any(st.avg_cores is not None for st in s.steps))

    cp_passes = [s for s in passes if s.critical_path_complete]
    cp_hits = sum(1 for s in cp_passes if s.on_execution_path or s.on_observed_path)
    slacks = [s.slack_seconds for s in cp_passes if s.slack_seconds is not None]
    costs = _summarize_costs(spec, non_skipped, passes)
    decisive = len(passes) + len(failed)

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
        p95_wall_seconds=round(_percentile(walls, 0.95), 2) if walls else None,
        median_queue_seconds=round(statistics.median(queues), 2) if queues else None,
        p95_queue_seconds=round(_percentile(queues, 0.95), 2) if queues else None,
        cpu_samples=len(avg_cores_list),
        median_cpu_coverage=round(statistics.median(cpu_covs), 4) if cpu_covs else None,
        median_avg_cores=round(statistics.median(avg_cores_list), 3) if avg_cores_list else None,
        p95_avg_cores=round(_percentile(avg_cores_list, 0.95), 3) if avg_cores_list else None,
        peak_cpu_samples=len(peaks),
        p95_peak_cores=round(_percentile(peaks, 0.95), 3) if peaks else None,
        max_peak_cores=round(max(peaks), 3) if peaks else None,
        memory_samples=len(mem_peaks),
        p95_memory_peak_bytes=_percentile_int(mem_peaks, 0.95),
        max_memory_peak_bytes=max(mem_peaks) if mem_peaks else None,
        memory_kills=sum(s.memory_kills for s in non_skipped),
        occupancy_samples=len(occupancies),
        median_slot_occupancy=round(statistics.median(occupancies), 4) if occupancies else None,
        max_configured_shards=max(shard_counts) if shard_counts else None,
        median_setup_wall_share=round(statistics.median(setup_shares), 4) if setup_shares else None,
        setup_peak_isolated=step_cpu_samples > 0 and (isolated_count / step_cpu_samples) >= 0.60,
        critical_path_samples=len(cp_passes),
        critical_path_rate=round(cp_hits / len(cp_passes), 4) if cp_passes else None,
        p10_slack_seconds=round(_percentile(slacks, 0.10), 2) if slacks else None,
        median_slack_seconds=round(statistics.median(slacks), 2) if slacks else None,
        priced_attempts=costs.priced_attempts,
        authoritative_cost_attempts=costs.authoritative_attempts,
        total_observed_cost_usd=costs.total_cost,
        median_pass_cost_usd=costs.median_pass_cost,
        effective_cost_per_pass_usd=costs.effective_cost_per_pass,
    )


def _action_for_transition(current: RunnerSpecV1, target: RunnerSpecV1) -> SizingAction:
    if current.cores is not None and target.cores is not None:
        if target.cores < current.cores:
            return SizingAction.DOWNSIZE
        if target.cores > current.cores:
            return SizingAction.UPSIZE
    if target.provider != current.provider:
        return SizingAction.SWITCH_PROVIDER
    if current.is_premium_tier and not target.is_premium_tier:
        return SizingAction.DOWNSIZE
    if not current.is_premium_tier and target.is_premium_tier:
        return SizingAction.UPSIZE
    return SizingAction.SWITCH_PROVIDER


def _projected_critical_path_delta(
    current: CohortStatsV1,
    latency_delta_seconds: float,
) -> tuple[float, list[SizingGuardV1]]:
    """Compute merge-gate critical-path delta, treating unknown critical path conservatively."""
    if current.critical_path_samples == 0:
        guard = SizingGuardV1(
            code=GuardCode.CRITICAL_PATH_UNKNOWN,
            severity=GuardSeverity.CAUTION,
            detail="Critical-path status is absent; latency changes are guarded conservatively as zero-slack.",
        )
        return round(latency_delta_seconds, 2), [guard]
    if latency_delta_seconds <= 0:
        if current.critical_path_rate is not None and current.critical_path_rate > 0:
            return round(latency_delta_seconds, 2), []
        return 0.0, []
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
    guards: list[SizingGuardV1] = []
    if cp_delta > policy.max_critical_path_regression_seconds or (
        current_wall > 0 and cp_delta / current_wall > policy.max_critical_path_regression_ratio
    ):
        guards.append(
            SizingGuardV1(
                code=GuardCode.CRITICAL_PATH_REGRESSION,
                severity=GuardSeverity.BLOCKER,
                detail=(
                    f"Critical-path regression (+{cp_delta:.1f}s) exceeds budget "
                    f"({policy.max_critical_path_regression_seconds:.0f}s / {policy.max_critical_path_regression_ratio:.0%})."
                ),
                observed=cp_delta,
                threshold=policy.max_critical_path_regression_seconds,
            )
        )
    elif enforce_wall_ratio and current_wall > 0 and wall_delta / current_wall > policy.max_wall_regression_ratio:
        guards.append(
            SizingGuardV1(
                code=GuardCode.CRITICAL_PATH_REGRESSION,
                severity=GuardSeverity.BLOCKER,
                detail=(
                    f"Worst-case wall slowdown (+{wall_delta:.1f}s, {wall_delta / current_wall:.0%}) "
                    f"exceeds max wall regression ratio ({policy.max_wall_regression_ratio:.0%})."
                ),
                observed=round(wall_delta / current_wall, 4),
                threshold=policy.max_wall_regression_ratio,
            )
        )
    return guards


def _cost_savings_guards(
    action: SizingAction,
    current_cost: Decimal,
    candidate_cost: Decimal,
    savings_pp: Decimal,
    savings_ratio: float,
    current_label: str,
    target_label: str,
    break_even: float | None,
    policy: SizingPolicyV1,
) -> list[SizingGuardV1]:
    if action not in {SizingAction.DOWNSIZE, SizingAction.SWITCH_PROVIDER}:
        return []
    if current_cost == 0:
        return [
            SizingGuardV1(
                code=GuardCode.ZERO_COST_BASELINE,
                severity=GuardSeverity.BLOCKER,
                detail="Current runner has $0/pass observed cost; switching produces no dollar savings.",
                observed=0.0,
            )
        ]
    if savings_pp <= 0:
        suffix = f" (break-even slowdown={break_even}x)" if break_even is not None else ""
        return [
            SizingGuardV1(
                code=GuardCode.PRICE_BREAK_ELIMINATES_SAVINGS,
                severity=GuardSeverity.BLOCKER,
                detail=(
                    f"Cost on {target_label} (${candidate_cost}/pass) does not beat "
                    f"{current_label} (${current_cost}/pass){suffix}."
                ),
                observed=float(savings_pp),
                threshold=float(policy.min_savings_per_pass_usd),
            )
        ]
    if savings_pp < policy.min_savings_per_pass_usd or savings_ratio < policy.min_savings_ratio:
        return [
            SizingGuardV1(
                code=GuardCode.INSUFFICIENT_SAVINGS,
                severity=GuardSeverity.BLOCKER,
                detail=(
                    f"Savings (${savings_pp}/pass, {savings_ratio:.1%}) is below policy threshold "
                    f"(${policy.min_savings_per_pass_usd}/pass and {policy.min_savings_ratio:.0%})."
                ),
                observed=savings_ratio,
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
    """Return ``(expected_wall_s, worst_case_wall_s)`` for moving one sample to ``target``.

    Downsizing uses the provable bang-bang upper bound ``min(W, U / c_peak) * (c_peak / C1 - 1)``
    on extra wall time, or per-phase step projection when step telemetry isolates a brief setup
    CPU peak. Single-runner upsizing caps scaling at 2x current cores so unmeasured multi-tier
    jumps are never extrapolated.
    """
    assert sample.wall_seconds is not None and sample.wall_seconds > 0
    wall, c0, c1 = sample.wall_seconds, current.cores, target.cores
    if c0 is None or c1 is None:
        return wall, wall
    if c1 == c0:
        return wall, wall * (1.05 if target.provider != current.provider else 1.0)

    used_core_s, covered_s, peak = sample.used_core_seconds, sample.covered_cpu_seconds, sample.peak_cores
    if used_core_s is None or covered_s is None or covered_s <= 0:
        return wall, wall

    full_work = used_core_s * (wall / covered_s)
    avg_c = used_core_s / covered_s

    if c1 > c0:
        if (
            peak is not None
            and peak >= c0 * policy.upsize_cpu_saturation_ratio
            and avg_c >= c0 * policy.upsize_avg_cpu_ratio
            and c0 > 1.0
        ):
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
            setup_wc = (
                min(setup_wall, setup_work / effective_peak) * (effective_peak / c1 - 1.0)
                if effective_peak > c1
                else 0.0
            )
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
) -> _ProjectedSampleRollup:
    exp_walls: list[float] = []
    wc_walls: list[float] = []
    exp_costs: list[Decimal] = []
    wc_costs: list[Decimal] = []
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
        c_exp = charge_runner_spec(target, exp_w)
        c_wc = charge_runner_spec(target, wc_w)
        if c_cur is not None and c_exp is not None and c_wc is not None:
            cur_costs.append(c_cur)
            exp_costs.append(c_exp)
            wc_costs.append(c_wc)

    exp_med = round(statistics.median(exp_walls), 2) if exp_walls else None
    wc_med = round(statistics.median(wc_walls), 2) if wc_walls else None
    exp_delta = round(exp_med - current.median_wall_seconds, 2) if exp_med is not None and current.median_wall_seconds is not None else None
    wc_delta = round(wc_med - current.median_wall_seconds, 2) if wc_med is not None and current.median_wall_seconds is not None else None
    cliff_share = round(cliff_hits / len(passes), 4) if passes and target.billing_unit == BillingUnit.PER_MINUTE else None

    cur_cost_pp = current.effective_cost_per_pass_usd
    if not passes or len(cur_costs) != len(passes) or cur_cost_pp is None:
        return _ProjectedSampleRollup(exp_med, wc_med, exp_delta, wc_delta, cliff_share, None, None, None, None, None, None, None, None, False)

    retry_mult = (
        cur_cost_pp / current.median_pass_cost_usd
        if current.median_pass_cost_usd is not None and current.median_pass_cost_usd > 0
        else Decimal(1)
    )
    exp_pp = _quantize_usd((sum(exp_costs, start=Decimal(0)) / Decimal(len(passes))) * retry_mult)
    wc_pp = _quantize_usd((sum(wc_costs, start=Decimal(0)) / Decimal(len(passes))) * retry_mult)
    exp_sav = _quantize_usd(cur_cost_pp - exp_pp)
    cons_sav = _quantize_usd(cur_cost_pp - wc_pp)
    exp_ratio = round(float(exp_sav / cur_cost_pp), 4) if cur_cost_pp > 0 else 0.0
    cons_ratio = round(float(cons_sav / cur_cost_pp), 4) if cur_cost_pp > 0 else 0.0
    return _ProjectedSampleRollup(
        exp_med,
        wc_med,
        exp_delta,
        wc_delta,
        cliff_share,
        exp_pp,
        wc_pp,
        exp_sav,
        cons_sav,
        exp_ratio,
        cons_ratio,
        _quantize_usd(exp_sav * Decimal(len(passes))),
        _quantize_usd(cons_sav * Decimal(len(passes))),
        True,
    )


def _comparative_reliability_guards(
    current: CohortStatsV1,
    target_cohort: CohortStatsV1,
    policy: SizingPolicyV1,
) -> list[SizingGuardV1]:
    guards: list[SizingGuardV1] = []
    if current.completed_passes < policy.min_comparative_samples or target_cohort.completed_passes < policy.min_comparative_samples:
        guards.append(
            SizingGuardV1(
                code=GuardCode.TARGET_OBSERVATIONS_SPARSE,
                severity=GuardSeverity.BLOCKER,
                detail=(
                    f"Comparative proof needs >= {policy.min_comparative_samples} passing runs on both runners "
                    f"(current={current.completed_passes}, target={target_cohort.completed_passes})."
                ),
                observed=float(min(current.completed_passes, target_cohort.completed_passes)),
                threshold=float(policy.min_comparative_samples),
            )
        )
    if current.workload_scope == WorkloadScope.FULL and target_cohort.workload_scope == WorkloadScope.SELECTED:
        guards.append(
            SizingGuardV1(
                code=GuardCode.SELECTIVE_ONLY_COHORT,
                severity=GuardSeverity.BLOCKER,
                detail="Observed runs on target runner only cover selective scope, not full scope.",
            )
        )
    if target_cohort.memory_kills > 0:
        guards.append(
            SizingGuardV1(
                code=GuardCode.OOM_KILLS_OBSERVED,
                severity=GuardSeverity.BLOCKER,
                detail=f"Target runner observed {target_cohort.memory_kills} OOM kill(s) in history.",
                observed=float(target_cohort.memory_kills),
                threshold=0.0,
            )
        )
    if (
        current.pass_rate is not None
        and target_cohort.pass_rate is not None
        and target_cohort.pass_rate < current.pass_rate - policy.max_failure_rate_regression
    ):
        guards.append(
            SizingGuardV1(
                code=GuardCode.FAILURE_RATE_REGRESSION,
                severity=GuardSeverity.BLOCKER,
                detail=f"Target pass rate ({target_cohort.pass_rate:.1%}) regressed below current ({current.pass_rate:.1%}).",
                observed=target_cohort.pass_rate,
                threshold=round(current.pass_rate - policy.max_failure_rate_regression, 4),
            )
        )
    if (
        current.retry_rate is not None
        and target_cohort.retry_rate is not None
        and target_cohort.retry_rate > current.retry_rate + policy.max_failure_rate_regression
    ):
        guards.append(
            SizingGuardV1(
                code=GuardCode.FAILURE_RATE_REGRESSION,
                severity=GuardSeverity.BLOCKER,
                detail=f"Target retry rate ({target_cohort.retry_rate:.1%}) increased above current ({current.retry_rate:.1%}).",
                observed=target_cohort.retry_rate,
                threshold=round(current.retry_rate + policy.max_failure_rate_regression, 4),
            )
        )
    return guards


def _evaluate_comparative(
    current: CohortStatsV1,
    target_cohort: CohortStatsV1,
    policy: SizingPolicyV1,
) -> CandidateEvaluationV1:
    """Evaluate a target runner that has direct historical runs for the same job."""
    target = target_cohort.runner
    action = _action_for_transition(current.runner, target)
    guards = _comparative_reliability_guards(current, target_cohort, policy)

    wall_delta = (
        round(target_cohort.median_wall_seconds - current.median_wall_seconds, 2)
        if target_cohort.median_wall_seconds is not None and current.median_wall_seconds is not None
        else None
    )
    queue_delta = (
        round(target_cohort.median_queue_seconds - current.median_queue_seconds, 2)
        if target_cohort.median_queue_seconds is not None and current.median_queue_seconds is not None
        else None
    )
    total_latency_delta = (wall_delta + max(0.0, queue_delta or 0.0)) if wall_delta is not None else None

    cp_delta: float | None = None
    if total_latency_delta is not None:
        cp_delta, cp_guards = _projected_critical_path_delta(current, total_latency_delta)
        guards.extend(cp_guards)
        if queue_delta is not None and queue_delta > policy.max_critical_path_regression_seconds and cp_delta > 0:
            guards.append(
                SizingGuardV1(
                    code=GuardCode.QUEUE_REGRESSION,
                    severity=GuardSeverity.BLOCKER,
                    detail=f"Target runner added +{queue_delta:.1f}s median queue wait on the critical path.",
                    observed=queue_delta,
                    threshold=policy.max_critical_path_regression_seconds,
                )
            )
        guards.extend(
            _critical_path_budget_guards(
                cp_delta, wall_delta or 0.0, current.median_wall_seconds or 0.0, policy, enforce_wall_ratio=False
            )
        )

    cur_cost, tgt_cost = current.effective_cost_per_pass_usd, target_cohort.effective_cost_per_pass_usd
    break_even = _break_even_multiplier(current.runner, target)
    savings_pp: Decimal | None = None
    savings_ratio: float | None = None
    window_savings: Decimal | None = None

    if cur_cost is None or tgt_cost is None:
        guards.append(
            SizingGuardV1(
                code=GuardCode.UNPRICED_RUNNER,
                severity=GuardSeverity.BLOCKER,
                detail="Cannot prove cost tradeoff without complete pricing on both current and target cohorts.",
            )
        )
    else:
        savings_pp = _quantize_usd(cur_cost - tgt_cost)
        savings_ratio = round(float(savings_pp / cur_cost), 4) if cur_cost > 0 else 0.0
        window_savings = _quantize_usd(savings_pp * Decimal(current.completed_passes))
        guards.extend(
            _cost_savings_guards(
                action, cur_cost, tgt_cost, savings_pp, savings_ratio,
                current.runner.runner_label, target.runner_label, break_even, policy,
            )
        )
        oom_fix = action == SizingAction.UPSIZE and current.memory_kills > 0 and target_cohort.memory_kills == 0
        speedup_win = (
            action == SizingAction.UPSIZE
            and cp_delta is not None
            and -cp_delta >= policy.min_upsize_critical_path_savings_seconds
        )
        if action == SizingAction.UPSIZE and not oom_fix and not speedup_win and savings_pp <= 0:
            guards.append(
                SizingGuardV1(
                    code=GuardCode.INSUFFICIENT_SAVINGS,
                    severity=GuardSeverity.BLOCKER,
                    detail="Larger runner did not fix OOM kills, beat the critical-path threshold, or reduce cost.",
                )
            )

    has_blocker = any(g.severity == GuardSeverity.BLOCKER for g in guards)
    sparse_codes = {GuardCode.TARGET_OBSERVATIONS_SPARSE, GuardCode.UNPRICED_RUNNER, GuardCode.SELECTIVE_ONLY_COHORT}
    # INVARIANT I2 (enforcement point): PROVEN requires direct comparable runs on both
    # current and target runners with zero blockers (sample floor, reliability, pricing, latency).
    tier = EvidenceTier.INSUFFICIENT if any(g.code in sparse_codes for g in guards) else EvidenceTier.PROVEN
    return CandidateEvaluationV1(
        target=target,
        action=action,
        evidence_tier=tier,
        confidence=DecisionConfidence.HIGH if not has_blocker else DecisionConfidence.LOW,
        eligible=not has_blocker,
        comparative_samples=target_cohort.completed_passes,
        expected_wall_seconds=target_cohort.median_wall_seconds,
        worst_case_wall_seconds=target_cohort.p95_wall_seconds,
        expected_wall_delta_seconds=wall_delta,
        worst_case_wall_delta_seconds=wall_delta,
        queue_delta_seconds=queue_delta,
        projected_critical_path_delta_seconds=cp_delta,
        current_cost_per_pass_usd=cur_cost,
        expected_cost_per_pass_usd=tgt_cost,
        worst_case_cost_per_pass_usd=tgt_cost,
        expected_savings_per_pass_usd=savings_pp,
        conservative_savings_per_pass_usd=savings_pp,
        expected_savings_ratio=savings_ratio,
        conservative_savings_ratio=savings_ratio,
        expected_window_savings_usd=window_savings,
        conservative_window_savings_usd=window_savings,
        break_even_slowdown_multiplier=break_even,
        guards=guards,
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
        guards.append(
            SizingGuardV1(
                code=GuardCode.SPARSE_SAMPLES,
                severity=GuardSeverity.BLOCKER,
                detail=f"Only {current.completed_passes} completed passing runs observed; need >= {policy.min_samples}.",
                observed=float(current.completed_passes),
                threshold=float(policy.min_samples),
            )
        )
    if current.occupancy_samples > 0 and current.cpu_samples == 0 and needs_cpu:
        guards.append(
            SizingGuardV1(
                code=GuardCode.OCCUPANCY_NOT_CPU,
                severity=GuardSeverity.BLOCKER,
                detail=(
                    "Shard slot occupancy was measured without CPU telemetry; slot occupancy includes waits/I/O "
                    "and cannot prove CPU headroom."
                ),
                observed=current.median_slot_occupancy,
            )
        )
    if needs_cpu:
        cpu_share = current.cpu_samples / current.completed_passes if current.completed_passes > 0 else 0.0
        if current.cpu_samples == 0 or cpu_share < policy.min_cpu_sample_share:
            guards.append(
                SizingGuardV1(
                    code=GuardCode.MISSING_CPU_TELEMETRY,
                    severity=GuardSeverity.BLOCKER,
                    detail=f"CPU telemetry covers {current.cpu_samples}/{current.completed_passes} passing runs (need >= {policy.min_cpu_sample_share:.0%}).",
                    observed=round(cpu_share, 4),
                    threshold=policy.min_cpu_sample_share,
                )
            )
        elif current.median_cpu_coverage is None or current.median_cpu_coverage < policy.min_cpu_coverage:
            guards.append(
                SizingGuardV1(
                    code=GuardCode.LOW_CPU_COVERAGE,
                    severity=GuardSeverity.BLOCKER,
                    detail=f"Median CPU counter coverage is {current.median_cpu_coverage or 0.0:.0%}; unobserved intervals cannot be counted as idle (need >= {policy.min_cpu_coverage:.0%}).",
                    observed=current.median_cpu_coverage or 0.0,
                    threshold=policy.min_cpu_coverage,
                )
            )
    if needs_peak_cpu and policy.require_peak_cpu_for_downsize:
        peak_share = current.peak_cpu_samples / current.completed_passes if current.completed_passes > 0 else 0.0
        if current.peak_cpu_samples == 0 or peak_share < policy.min_cpu_sample_share:
            guards.append(
                SizingGuardV1(
                    code=GuardCode.MISSING_PEAK_CPU,
                    severity=GuardSeverity.BLOCKER,
                    detail=f"Peak CPU samples cover {current.peak_cpu_samples}/{current.completed_passes} runs; average CPU alone hides burst parallelism.",
                    observed=round(peak_share, 4),
                    threshold=policy.min_cpu_sample_share,
                )
            )
    if needs_memory and policy.require_memory_for_downsize:
        mem_share = current.memory_samples / current.total_attempts if current.total_attempts > 0 else 0.0
        if current.memory_samples == 0 or mem_share < policy.min_memory_sample_share:
            guards.append(
                SizingGuardV1(
                    code=GuardCode.MISSING_MEMORY_TELEMETRY,
                    severity=GuardSeverity.BLOCKER,
                    detail=f"Peak memory covers {current.memory_samples}/{current.total_attempts} attempts; shrinking RAM without measured memory headroom is blocked.",
                    observed=round(mem_share, 4),
                    threshold=policy.min_memory_sample_share,
                )
            )
    return guards


def _modelled_resource_guards(
    current: CohortStatsV1,
    target: RunnerSpecV1,
    action: SizingAction,
    policy: SizingPolicyV1,
) -> tuple[list[SizingGuardV1], bool]:
    """Check OOM, retry stability, memory headroom, shards, queue dominance, and setup peak isolation."""
    guards: list[SizingGuardV1] = []
    is_downsize = action == SizingAction.DOWNSIZE
    is_upsize = action == SizingAction.UPSIZE

    if current.memory_kills > 0:
        if is_upsize:
            guards.append(
                SizingGuardV1(
                    code=GuardCode.OOM_KILLS_OBSERVED,
                    severity=GuardSeverity.INFO,
                    detail=f"Upsize addresses {current.memory_kills} observed OOM kill(s) on {current.runner.runner_label}.",
                    observed=float(current.memory_kills),
                    threshold=0.0,
                )
            )
            if (
                current.runner.memory_limit_bytes is not None
                and target.memory_limit_bytes is not None
                and target.memory_limit_bytes <= current.runner.memory_limit_bytes
            ):
                guards.append(
                    SizingGuardV1(
                        code=GuardCode.MEMORY_HEADROOM_INSUFFICIENT,
                        severity=GuardSeverity.BLOCKER,
                        detail="Target runner does not provide more memory than the OOM-killed current runner.",
                    )
                )
        else:
            guards.append(
                SizingGuardV1(
                    code=GuardCode.OOM_KILLS_OBSERVED,
                    severity=GuardSeverity.BLOCKER,
                    detail=f"Observed {current.memory_kills} OOM kill(s) on current runner; downsizing is blocked.",
                    observed=float(current.memory_kills),
                    threshold=0.0,
                )
            )

    if is_downsize:
        if current.retry_rate is not None and current.retry_rate > policy.max_retry_rate_for_downsize:
            guards.append(
                SizingGuardV1(
                    code=GuardCode.UNSTABLE_JOB_RETRIES,
                    severity=GuardSeverity.BLOCKER,
                    detail=f"Retry rate ({current.retry_rate:.1%}) exceeds {policy.max_retry_rate_for_downsize:.0%}; stabilize retries before downsizing.",
                    observed=current.retry_rate,
                    threshold=policy.max_retry_rate_for_downsize,
                )
            )
        if current.pass_rate is not None and current.pass_rate < policy.min_pass_rate_for_downsize:
            guards.append(
                SizingGuardV1(
                    code=GuardCode.UNSTABLE_JOB_RETRIES,
                    severity=GuardSeverity.BLOCKER,
                    detail=f"Pass rate ({current.pass_rate:.1%}) is below {policy.min_pass_rate_for_downsize:.0%}; downsizing an unreliable job is blocked.",
                    observed=current.pass_rate,
                    threshold=policy.min_pass_rate_for_downsize,
                )
            )

    # Any observed peak memory (including setup spikes and failed attempts) must fit target RAM headroom.
    if current.max_memory_peak_bytes is not None and target.memory_limit_bytes is not None and target.memory_limit_bytes > 0:
        ratio = current.max_memory_peak_bytes / target.memory_limit_bytes
        if ratio > policy.memory_headroom_ratio:
            guards.append(
                SizingGuardV1(
                    code=GuardCode.MEMORY_HEADROOM_INSUFFICIENT,
                    severity=GuardSeverity.BLOCKER,
                    detail=(
                        f"Max observed peak memory ({current.max_memory_peak_bytes:,} B) uses {ratio:.0%} of "
                        f"{target.runner_label}'s {target.memory_limit_bytes:,} B RAM limit "
                        f"(max allowed {policy.memory_headroom_ratio:.0%})."
                    ),
                    observed=round(ratio, 4),
                    threshold=policy.memory_headroom_ratio,
                )
            )

    if is_downsize and current.max_configured_shards is not None and target.cores is not None and target.cores < current.max_configured_shards:
        oversubscribed = current.p95_peak_cores is not None and current.p95_peak_cores > target.cores
        guards.append(
            SizingGuardV1(
                code=GuardCode.SHARDS_EXCEED_TARGET_CORES,
                severity=GuardSeverity.BLOCKER if oversubscribed else GuardSeverity.CAUTION,
                detail=f"Job runs {current.max_configured_shards} local shards on {target.cores:g} target cores; verify shard count alongside runner size.",
                observed=float(current.max_configured_shards),
                threshold=target.cores,
            )
        )

    queue_dominant = False
    if current.median_queue_seconds is not None and current.median_wall_seconds is not None and (current.median_queue_seconds + current.median_wall_seconds) > 0:
        q_share = current.median_queue_seconds / (current.median_queue_seconds + current.median_wall_seconds)
        if q_share >= policy.queue_dominant_share:
            queue_dominant = True
            guards.append(
                SizingGuardV1(
                    code=GuardCode.QUEUE_TIME_DOMINANT,
                    severity=GuardSeverity.INFO,
                    detail=f"Queue wait accounts for {q_share:.0%} of total job latency (median queue {current.median_queue_seconds:.1f}s vs wall {current.median_wall_seconds:.1f}s).",
                    observed=round(q_share, 4),
                    threshold=policy.queue_dominant_share,
                )
            )

    if current.setup_peak_isolated and is_downsize:
        guards.append(
            SizingGuardV1(
                code=GuardCode.SETUP_PEAK_ISOLATED,
                severity=GuardSeverity.INFO,
                detail="Step telemetry isolates peak CPU to a brief setup phase; work phase is projected independently.",
                observed=current.median_setup_wall_share,
                threshold=policy.setup_peak_max_wall_share,
            )
        )
    return guards, queue_dominant


def _evaluate_modelled(
    current: CohortStatsV1,
    passes: Sequence[JobSizingSampleV1],
    target: RunnerSpecV1,
    scope_guards: Sequence[SizingGuardV1],
    policy: SizingPolicyV1,
) -> CandidateEvaluationV1:
    """Evaluate a target runner from single-runner history (always <= CANDIDATE, never PROVEN)."""
    action = _action_for_transition(current.runner, target)
    is_downsize = action == SizingAction.DOWNSIZE
    is_upsize = action == SizingAction.UPSIZE
    shrinks_ram = (
        current.runner.memory_limit_bytes is not None
        and target.memory_limit_bytes is not None
        and target.memory_limit_bytes < current.runner.memory_limit_bytes
    )
    oom_driven = is_upsize and current.memory_kills > 0

    guards = _baseline_evidence_guards(
        current,
        [] if oom_driven else scope_guards,
        policy,
        require_min_samples=not oom_driven,
        needs_cpu=(not oom_driven) and (current.runner.cores != target.cores),
        needs_peak_cpu=is_downsize and current.runner.cores != target.cores,
        needs_memory=shrinks_ram,
    )
    if target.provider != current.runner.provider and not policy.allow_cross_provider:
        guards.append(
            SizingGuardV1(
                code=GuardCode.CROSS_PROVIDER_DISALLOWED,
                severity=GuardSeverity.BLOCKER,
                detail="Cross-provider modelled recommendations require allow_cross_provider=True or observed runs.",
            )
        )

    res_guards, queue_dominant = _modelled_resource_guards(current, target, action, policy)
    guards.extend(res_guards)

    proj = _project_cohort_samples(current, passes, target, policy)
    cp_delta: float | None = None
    if proj.worst_case_wall_delta_seconds is not None:
        cp_delta, cp_guards = _projected_critical_path_delta(
            current,
            proj.worst_case_wall_delta_seconds if is_downsize else (proj.expected_wall_delta_seconds or 0.0),
        )
        guards.extend(cp_guards)
        if is_downsize:
            guards.extend(
                _critical_path_budget_guards(
                    cp_delta,
                    proj.worst_case_wall_delta_seconds,
                    current.median_wall_seconds or 0.0,
                    policy,
                    enforce_wall_ratio=True,
                )
            )
            if (
                current.median_setup_wall_share is not None
                and current.median_setup_wall_share >= policy.setup_dominated_wall_share
                and proj.worst_case_wall_delta_seconds > policy.max_critical_path_regression_seconds
            ):
                guards.append(
                    SizingGuardV1(
                        code=GuardCode.SETUP_DOMINATED,
                        severity=GuardSeverity.BLOCKER,
                        detail=(
                            f"Setup accounts for {current.median_setup_wall_share:.0%} of job wall time and "
                            f"would regress by +{proj.worst_case_wall_delta_seconds:.1f}s on {target.runner_label}."
                        ),
                        observed=current.median_setup_wall_share,
                        threshold=policy.setup_dominated_wall_share,
                    )
                )

    break_even = _break_even_multiplier(current.runner, target)
    if not proj.pricing_complete:
        if not oom_driven:
            guards.append(
                SizingGuardV1(
                    code=GuardCode.UNPRICED_RUNNER,
                    severity=GuardSeverity.BLOCKER,
                    detail=f"Missing pricing rate for {current.runner.runner_label} or {target.runner_label}.",
                )
            )
    else:
        assert current.effective_cost_per_pass_usd is not None
        assert proj.worst_case_cost_per_pass_usd is not None
        assert proj.conservative_savings_per_pass_usd is not None
        assert proj.conservative_savings_ratio is not None
        if proj.rounding_cliff_share is not None and proj.rounding_cliff_share > 0 and is_downsize:
            guards.append(
                SizingGuardV1(
                    code=GuardCode.MINUTE_ROUNDING_CLIFF,
                    severity=GuardSeverity.CAUTION,
                    detail=f"{proj.rounding_cliff_share:.0%} of runs cross a 60-second per-minute billing boundary under conservative slowdown on {target.runner_label}.",
                    observed=proj.rounding_cliff_share,
                )
            )
        guards.extend(
            _cost_savings_guards(
                action,
                current.effective_cost_per_pass_usd,
                proj.worst_case_cost_per_pass_usd,
                proj.conservative_savings_per_pass_usd,
                proj.conservative_savings_ratio,
                current.runner.runner_label,
                target.runner_label,
                break_even,
                policy,
            )
        )
        if is_upsize and not oom_driven:
            mem_pressure_high = (
                current.max_memory_peak_bytes is not None
                and current.runner.memory_limit_bytes is not None
                and current.runner.memory_limit_bytes > 0
                and current.max_memory_peak_bytes / current.runner.memory_limit_bytes >= policy.high_memory_pressure_ratio
            )
            cpu_saturated = (
                current.runner.cores is not None
                and current.p95_peak_cores is not None
                and current.median_avg_cores is not None
                and current.p95_peak_cores >= current.runner.cores * policy.upsize_cpu_saturation_ratio
                and current.median_avg_cores >= current.runner.cores * policy.upsize_avg_cpu_ratio
            )
            cp_gain = -(cp_delta or 0.0)
            if mem_pressure_high:
                guards.append(
                    SizingGuardV1(
                        code=GuardCode.MEMORY_PRESSURE_HIGH,
                        severity=GuardSeverity.INFO,
                        detail="Peak memory approaches current runner RAM ceiling; upsize provides safety headroom.",
                    )
                )
            elif not (cpu_saturated and cp_gain >= policy.min_upsize_critical_path_savings_seconds and not queue_dominant):
                guards.append(
                    SizingGuardV1(
                        code=GuardCode.INSUFFICIENT_SAVINGS,
                        severity=GuardSeverity.BLOCKER,
                        detail=f"Upsizing requires OOM/high-memory pressure or CPU saturation saving >= {policy.min_upsize_critical_path_savings_seconds:.0f}s on the critical path.",
                        observed=cp_gain,
                        threshold=policy.min_upsize_critical_path_savings_seconds,
                    )
                )

    has_blocker = any(g.severity == GuardSeverity.BLOCKER for g in guards)
    has_insufficiency = any(g.severity == GuardSeverity.BLOCKER and g.code in _INSUFFICIENCY_CODES for g in guards)
    has_caution = any(g.severity == GuardSeverity.CAUTION for g in guards)
    # INVARIANT I1 & I2 (enforcement point): single-runner modelled evaluations NEVER claim
    # EvidenceTier.PROVEN and NEVER become eligible when an evidence-insufficiency blocker holds.
    tier = EvidenceTier.INSUFFICIENT if has_insufficiency else EvidenceTier.CANDIDATE
    confidence = DecisionConfidence.LOW if has_blocker else (DecisionConfidence.MEDIUM if has_caution else DecisionConfidence.HIGH)
    return CandidateEvaluationV1(
        target=target,
        action=action,
        evidence_tier=tier,
        confidence=confidence,
        eligible=not has_blocker,
        comparative_samples=0,
        expected_wall_seconds=proj.expected_wall_seconds,
        worst_case_wall_seconds=proj.worst_case_wall_seconds,
        expected_wall_delta_seconds=proj.expected_wall_delta_seconds,
        worst_case_wall_delta_seconds=proj.worst_case_wall_delta_seconds,
        queue_delta_seconds=None,
        projected_critical_path_delta_seconds=cp_delta,
        current_cost_per_pass_usd=current.effective_cost_per_pass_usd,
        expected_cost_per_pass_usd=proj.expected_cost_per_pass_usd,
        worst_case_cost_per_pass_usd=proj.worst_case_cost_per_pass_usd,
        expected_savings_per_pass_usd=proj.expected_savings_per_pass_usd,
        conservative_savings_per_pass_usd=proj.conservative_savings_per_pass_usd,
        expected_savings_ratio=proj.expected_savings_ratio,
        conservative_savings_ratio=proj.conservative_savings_ratio,
        expected_window_savings_usd=proj.expected_window_savings_usd,
        conservative_window_savings_usd=proj.conservative_window_savings_usd,
        break_even_slowdown_multiplier=break_even,
        rounding_cliff_share=proj.rounding_cliff_share,
        guards=guards,
    )


def _select_best_candidate(
    current: CohortStatsV1,
    evaluations: Sequence[CandidateEvaluationV1],
) -> CandidateEvaluationV1 | None:
    eligible = [ev for ev in evaluations if ev.eligible]
    if not eligible:
        return None
    if current.memory_kills > 0:
        oom_upsizes = [ev for ev in eligible if ev.action == SizingAction.UPSIZE]
        if oom_upsizes:
            return min(
                oom_upsizes,
                key=lambda ev: (
                    ev.evidence_tier != EvidenceTier.PROVEN,
                    ev.target.memory_limit_bytes or float("inf"),
                    ev.target.cores or float("inf"),
                    ev.target.runner_label,
                ),
            )
    proven = [ev for ev in eligible if ev.evidence_tier == EvidenceTier.PROVEN]
    if proven:
        return max(
            proven,
            key=lambda ev: (
                ev.conservative_window_savings_usd or Decimal(0),
                -(ev.projected_critical_path_delta_seconds or 0.0),
                -(ev.target.cores or 0.0),
                ev.target.runner_label,
            ),
        )
    cost_candidates = [ev for ev in eligible if ev.action in {SizingAction.DOWNSIZE, SizingAction.SWITCH_PROVIDER}]
    if cost_candidates:
        return max(
            cost_candidates,
            key=lambda ev: (
                ev.conservative_window_savings_usd or Decimal(0),
                -(ev.projected_critical_path_delta_seconds or 0.0),
                ev.confidence == DecisionConfidence.HIGH,
                ev.target.runner_label,
            ),
        )
    upsizes = [ev for ev in eligible if ev.action == SizingAction.UPSIZE]
    if upsizes:
        return min(
            upsizes,
            key=lambda ev: (
                ev.target.cores or float("inf"),
                ev.projected_critical_path_delta_seconds or 0.0,
                ev.target.runner_label,
            ),
        )
    return None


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
        existing = by_runner.get(spec.runner_label)
        if existing is None:
            by_runner[spec.runner_label] = (spec, [sample])
        else:
            existing[1].append(sample)

    current_label = max(
        by_runner,
        key=lambda label: (max(_sample_timestamp(s) for s in by_runner[label][1]), len(by_runner[label][1]), label),
    )
    current_spec, current_raw = by_runner[current_label]
    scope, current_scoped, scope_guards = _select_comparable_scope(current_raw)
    current_stats = _summarize_cohort(current_spec, scope, current_scoped, policy)
    current_passes = [s for s in current_scoped if _sample_is_pass(s)]

    alt_cohorts: dict[str, CohortStatsV1] = {}
    for label, (spec, alt_samples) in sorted(by_runner.items()):
        if label != current_label:
            alt_scope, alt_scoped, _ = _select_comparable_scope(alt_samples)
            alt_cohorts[label] = _summarize_cohort(spec, alt_scope, alt_scoped, policy)

    privacy_values = {s.repository_private for s in job_samples if s.repository_private is not None}
    repo_private = next(iter(privacy_values)) if len(privacy_values) == 1 else None
    candidates = candidate_runners_for(
        current_spec,
        rates=rates,
        observed_alternatives=[cohort.runner for cohort in alt_cohorts.values()],
        repository_private=repo_private,
        allow_cross_provider=policy.allow_cross_provider,
        allow_jog_max=policy.allow_jog_max,
        extra_candidates=extra_candidates,
    )

    evaluations: list[CandidateEvaluationV1] = []
    for target in candidates:
        alt = alt_cohorts.get(target.runner_label)
        if alt is not None and alt.completed_passes >= policy.min_comparative_samples:
            evaluations.append(_evaluate_comparative(current_stats, alt, policy))
        else:
            ev = _evaluate_modelled(current_stats, current_passes, target, scope_guards, policy)
            if alt is not None:
                note = SizingGuardV1(
                    code=GuardCode.TARGET_OBSERVATIONS_SPARSE,
                    severity=GuardSeverity.INFO,
                    detail=f"Only {alt.completed_passes} passing run(s) observed on {target.runner_label} (need >= {policy.min_comparative_samples} for proven comparative savings).",
                    observed=float(alt.completed_passes),
                    threshold=float(policy.min_comparative_samples),
                )
                ev = ev.model_copy(update={"comparative_samples": alt.completed_passes, "guards": [*ev.guards, note]})
            evaluations.append(ev)

    job_fam = job_samples[0].job_family
    chosen = _select_best_candidate(current_stats, evaluations)
    if chosen is not None:
        return SizingDecisionV1(
            repository=repository,
            workflow_name=workflow_name,
            job_name=job_name,
            job_family=job_fam,
            action=chosen.action,
            evidence_tier=chosen.evidence_tier,
            confidence=chosen.confidence,
            current=current_stats,
            recommended=chosen,
            candidates=evaluations,
            observed_alternative_cohorts=list(alt_cohorts.values()),
            guards=chosen.guards,
        )

    baseline_guards = _baseline_evidence_guards(
        current_stats, scope_guards, policy, needs_cpu=True, needs_peak_cpu=True, needs_memory=True
    )
    if current_stats.effective_cost_per_pass_usd is None:
        baseline_guards.append(
            SizingGuardV1(
                code=GuardCode.UNPRICED_RUNNER,
                severity=GuardSeverity.BLOCKER,
                detail=f"Current runner {current_spec.runner_label} has no resolved pricing rate.",
            )
        )
    if current_stats.memory_kills > 0:
        baseline_guards.append(
            SizingGuardV1(
                code=GuardCode.OOM_KILLS_OBSERVED,
                severity=GuardSeverity.BLOCKER,
                detail=f"Observed {current_stats.memory_kills} OOM kill(s), but no larger candidate runner is configured.",
                observed=float(current_stats.memory_kills),
                threshold=0.0,
            )
        )
    if any(g.severity == GuardSeverity.BLOCKER for g in baseline_guards):
        return SizingDecisionV1(
            repository=repository,
            workflow_name=workflow_name,
            job_name=job_name,
            job_family=job_fam,
            action=SizingAction.HOLD,
            evidence_tier=EvidenceTier.INSUFFICIENT,
            confidence=DecisionConfidence.LOW,
            current=current_stats,
            recommended=None,
            candidates=evaluations,
            observed_alternative_cohorts=list(alt_cohorts.values()),
            guards=baseline_guards,
        )

    keep_tier = EvidenceTier.PROVEN if any(ev.evidence_tier == EvidenceTier.PROVEN for ev in evaluations) else EvidenceTier.CANDIDATE
    return SizingDecisionV1(
        repository=repository,
        workflow_name=workflow_name,
        job_name=job_name,
        job_family=job_fam,
        action=SizingAction.KEEP,
        evidence_tier=keep_tier,
        confidence=DecisionConfidence.HIGH,
        current=current_stats,
        recommended=None,
        candidates=evaluations,
        observed_alternative_cohorts=list(alt_cohorts.values()),
        guards=baseline_guards,
    )


def _opportunity_sort_key(decision: SizingDecisionV1) -> tuple[int, int, Decimal, float, float, str, str, str]:
    rec = decision.recommended
    assert rec is not None
    is_oom_fix = decision.action == SizingAction.UPSIZE and decision.current.memory_kills > 0
    savings = rec.conservative_window_savings_usd or Decimal(0)
    cp_saved = -(rec.projected_critical_path_delta_seconds or 0.0)
    return (
        0 if is_oom_fix else 1,
        0 if decision.evidence_tier == EvidenceTier.PROVEN else 1,
        -savings,
        -cp_saved,
        rec.projected_critical_path_delta_seconds or 0.0,
        decision.repository,
        decision.workflow_name,
        decision.job_name,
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
        _decide_job(
            repo, wf, job_name, job_samples,
            policy=active_policy, rates=rates, pricing_plugins=pricing_plugins, extra_candidates=extra_candidates,
        )
        for (repo, wf, job_name), job_samples in sorted(by_job.items())
    ]

    actionable = [d for d in raw_decisions if d.action in {SizingAction.DOWNSIZE, SizingAction.UPSIZE, SizingAction.SWITCH_PROVIDER}]
    non_actionable = [d for d in raw_decisions if d.action in {SizingAction.KEEP, SizingAction.HOLD}]

    actionable.sort(key=_opportunity_sort_key)
    ranked_opportunities = [decision.model_copy(update={"rank": idx}) for idx, decision in enumerate(actionable, start=1)]
    non_actionable.sort(
        key=lambda d: (-(d.current.total_observed_cost_usd or Decimal(0)), d.repository, d.workflow_name, d.job_name)
    )
    all_decisions = [*ranked_opportunities, *non_actionable]

    # INVARIANT I3 (enforcement point): Proven savings and candidate savings are accumulated
    # in separate fields and never summed into one blended total.
    proven_savings = Decimal(0)
    cand_exp_savings = Decimal(0)
    cand_cons_savings = Decimal(0)
    for decision in ranked_opportunities:
        rec = decision.recommended
        assert rec is not None
        if decision.evidence_tier == EvidenceTier.PROVEN:
            if rec.conservative_window_savings_usd is not None and rec.conservative_window_savings_usd > 0:
                proven_savings += rec.conservative_window_savings_usd
        elif decision.evidence_tier == EvidenceTier.CANDIDATE:
            if rec.expected_window_savings_usd is not None and rec.expected_window_savings_usd > 0:
                cand_exp_savings += rec.expected_window_savings_usd
            if rec.conservative_window_savings_usd is not None and rec.conservative_window_savings_usd > 0:
                cand_cons_savings += rec.conservative_window_savings_usd

    observed_costs = [d.current.total_observed_cost_usd for d in all_decisions]
    all_priced = bool(all_decisions) and all(c is not None for c in observed_costs)
    total_observed_cost = (
        _quantize_usd(sum((c for c in observed_costs if c is not None), start=Decimal(0))) if all_priced else None
    )

    summary = SizingSummaryV1(
        input_samples=len(raw_list),
        deduplicated_samples=len(deduped),
        jobs_evaluated=len(all_decisions),
        opportunities_count=len(ranked_opportunities),
        proven_opportunities=sum(1 for d in ranked_opportunities if d.evidence_tier == EvidenceTier.PROVEN),
        candidate_opportunities=sum(1 for d in ranked_opportunities if d.evidence_tier == EvidenceTier.CANDIDATE),
        oom_upsize_opportunities=sum(
            1 for d in ranked_opportunities if d.action == SizingAction.UPSIZE and d.current.memory_kills > 0
        ),
        kept_jobs=sum(1 for d in non_actionable if d.action == SizingAction.KEEP),
        held_jobs=sum(1 for d in non_actionable if d.action == SizingAction.HOLD),
        total_observed_cost_usd=total_observed_cost,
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
    raw_count, samples = extract_reports(
        reports,
        rates=rates,
        repository_private=repository_private,
        pricing_plugins=pricing_plugins,
    )
    plan = analyze_sizing(
        samples,
        policy=policy,
        rates=rates,
        pricing_plugins=pricing_plugins,
        extra_candidates=extra_candidates,
    )
    if plan.summary.input_samples != raw_count:
        plan = plan.model_copy(
            update={"summary": plan.summary.model_copy(update={"input_samples": raw_count})}
        )
    return plan
