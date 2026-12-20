"""
Pure CI observability accounting and rendering.
"""

from __future__ import annotations

import math
import re
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, JsonValue

from ci_esta.ci_observability import brand, markdown, optional_selection, work_selection
from ci_esta.ci_observability.critical_path import analyze
from ci_esta.ci_observability.efficiency import execution_badge, render_avoided_work, render_sharding, reuse_badge
from ci_esta.ci_observability.enrichment.primitives import format_seconds
from ci_esta.ci_observability.impact import render_impact
from ci_esta.ci_observability.models import (
    PYTEST_TIMING_SIGNAL,
    ActionsJobGateSelectorV1,
    CiObservabilityReportV1,
    CollectionStatus,
    CommitStatusGateSelectorV1,
    GateKind,
    GateSelectorV1,
    GitHubCommitStatusV1,
    GitHubJobV1,
    GitHubRunJobsV1,
    GitHubRunV1,
    GitHubStepV1,
    ObservedGateV1,
    ObservedJobV1,
    ObservedStepV1,
    OverlappingRunCostV1,
    OverlappingRunnerCostV1,
    RepositorySignalV1,
    RunnerCostV1,
    RunnerSkuCostV1,
    RunnerSkuRateV1,
    RunProvenanceV1,
    StickySnapshotV1,
    TimingStatus,
)
from ci_esta.ci_observability.pricing import (
    JOG_PRICING_URL,
    PRICING_URL,
    JogPricingSetting,
    JogRate,
    is_catalog_sku,
    is_jog_sku,
    matching_rate,
)
from ci_esta.ci_observability.timeline import render_timeline
from ci_esta.timing import elapsed_seconds

STICKY_MARKER = "<!-- ci-observability-v1 -->"
#: The keyed sticky marker's prefix. A bare marker is never a substring of a keyed one.
STICKY_KEY_MARKER_PREFIX = "<!-- ci-observability-v1 key="
SNAPSHOT_MARKER_PREFIX = "<!-- ci-observability-snapshot "


def _elapsed(start: datetime | None, end: datetime | None, *, allow_zero: bool = False) -> float | None:
    seconds = elapsed_seconds(start, end)
    return round(seconds, 1) if seconds is not None and (seconds > 0 or allow_zero) else None


def _observe_step(step: GitHubStepV1, observed_at: datetime) -> ObservedStepV1:
    timing_status = TimingStatus.NOT_TIMED
    wall_seconds: float | None = None
    end = step.completed_at
    accrued = end is None and step.status == "in_progress"
    if accrued:
        end = observed_at
    if step.conclusion != "skipped" and step.started_at is not None and end is not None:
        seconds = (end - step.started_at).total_seconds()
        # GitHub timestamps have second precision: a real short step may measure 0s.
        if seconds >= 0:
            wall_seconds = round(seconds, 1)
            timing_status = TimingStatus.ACCRUED if accrued else TimingStatus.COMPLETE
    return ObservedStepV1(**step.model_dump(), timing_status=timing_status, wall_seconds=wall_seconds)


def _observe_job(job: GitHubJobV1, timeline_start: datetime | None, observed_at: datetime) -> ObservedJobV1:
    wall_seconds: float | None = None
    timing_status = TimingStatus.NOT_TIMED
    effective_end = job.completed_at

    if job.conclusion != "skipped":
        wall_seconds = _elapsed(job.started_at, job.completed_at)
        if wall_seconds is not None:
            timing_status = TimingStatus.COMPLETE
        elif job.status == "in_progress":
            wall_seconds = _elapsed(job.started_at, observed_at)
            effective_end = observed_at
            if wall_seconds is not None:
                timing_status = TimingStatus.ACCRUED

    rounded_minutes = math.ceil(wall_seconds / 60) if wall_seconds is not None else None
    lower_boundary = 60 * (rounded_minutes - 1) if rounded_minutes is not None else None
    upper_boundary = 60 * rounded_minutes if rounded_minutes is not None else None
    return ObservedJobV1(
        job_id=job.id,
        name=job.name,
        run_attempt=job.run_attempt,
        source_run_id=job.source_run_id,
        parent_run_attempt=job.parent_run_attempt,
        status=job.status,
        conclusion=job.conclusion,
        timing_status=timing_status,
        started_at=job.started_at,
        completed_at=job.completed_at,
        wall_seconds=wall_seconds,
        start_offset_seconds=_elapsed(timeline_start, job.started_at, allow_zero=True),
        end_offset_seconds=_elapsed(timeline_start, effective_end, allow_zero=True),
        queued_offset_seconds=_elapsed(timeline_start, job.created_at, allow_zero=True),
        queue_seconds=_elapsed(job.created_at, job.started_at, allow_zero=True) if job.conclusion != "skipped" else None,
        rounded_minutes=rounded_minutes,
        rounding_waste_seconds=(
            round(upper_boundary - wall_seconds, 1) if upper_boundary is not None and wall_seconds is not None else None
        ),
        seconds_to_save_minute=(
            round(wall_seconds - lower_boundary, 1) if lower_boundary is not None and wall_seconds is not None else None
        ),
        seconds_until_next_minute=(
            round(upper_boundary - wall_seconds, 1) if upper_boundary is not None and wall_seconds is not None else None
        ),
        runner_labels=job.labels,
        runner_name=job.runner_name,
        runner_group_name=job.runner_group_name,
        steps=[_observe_step(step, observed_at) for step in job.steps],
    )


def _observe_actions_gate(
    selector: ActionsJobGateSelectorV1,
    latest_jobs: list[GitHubJobV1],
    run: GitHubRunV1,
) -> ObservedGateV1:
    matches = [item for item in latest_jobs if (
        item.name == selector.job_name if selector.job_name is not None else item.runner_name == selector.runner_name
    )]
    # Ambiguous names cannot prove a gate: never choose a passing duplicate over a failure.
    job = matches[0] if len(matches) == 1 else None
    identity = selector.job_name if selector.job_name is not None else selector.runner_name
    assert identity is not None  # Validated by ActionsJobGateSelectorV1.one_identity.
    completed_at = job.completed_at if job is not None else None
    return ObservedGateV1(
        kind=GateKind.ACTIONS_JOB,
        identity=identity,
        display_name=selector.display_name or (job.name if job is not None else identity),
        status=job.status if job is not None else "missing",
        conclusion=job.conclusion if job is not None else None,
        matched=job is not None,
        observed_job_id=job.id if job is not None else None,
        completed_at=completed_at,
        elapsed_from_creation_seconds=_elapsed(run.created_at, completed_at),
        elapsed_from_run_start_seconds=_elapsed(run.run_started_at, completed_at),
        direct_prerequisites=selector.direct_prerequisites,
    )


def _observe_status_gate(
    selector: CommitStatusGateSelectorV1,
    statuses: list[GitHubCommitStatusV1],
    run: GitHubRunV1,
) -> ObservedGateV1:
    status = next((item for item in statuses if item.context == selector.context), None)
    completed_at = status.updated_at if status is not None and status.state != "pending" else None
    return ObservedGateV1(
        kind=GateKind.COMMIT_STATUS,
        identity=selector.context,
        display_name=selector.display_name or selector.context,
        status=status.state if status is not None else "missing",
        conclusion=status.state if status is not None and status.state != "pending" else None,
        matched=status is not None,
        observed_job_id=None,
        completed_at=completed_at,
        elapsed_from_creation_seconds=_elapsed(run.created_at, completed_at),
        elapsed_from_run_start_seconds=_elapsed(run.run_started_at, completed_at),
        direct_prerequisites=selector.direct_prerequisites,
    )


def _observe_gate(
    selector: GateSelectorV1,
    latest_jobs: list[GitHubJobV1],
    statuses: list[GitHubCommitStatusV1],
    run: GitHubRunV1,
) -> ObservedGateV1:
    if isinstance(selector, ActionsJobGateSelectorV1):
        return _observe_actions_gate(selector, latest_jobs, run)
    return _observe_status_gate(selector, statuses, run)


def _complete_merge_elapsed(
    gates: list[ObservedGateV1],
    *,
    from_creation: bool,
) -> float | None:
    if not gates:
        return None
    values: list[float] = []
    for gate in gates:
        # A terminal failure is a check completion, never merge readiness. Only
        # selected successful gates set this clock; reporting jobs/run updates do not.
        if not gate.matched or gate.conclusion != "success":
            return None
        value = gate.elapsed_from_creation_seconds if from_creation else gate.elapsed_from_run_start_seconds
        if value is None:
            return None
        values.append(value)
    return max(values)


def _runner_cost(
    jobs: list[ObservedJobV1],
    rates: list[RunnerSkuRateV1],
    repository_private: bool | None = None,
    *,
    jog_pricing: JogPricingSetting = "auto",
) -> RunnerCostV1:
    costed = [job for job in jobs if job.wall_seconds is not None and job.rounded_minutes is not None]
    rates_by_label = {rate.runner_label: rate for rate in rates}
    if len(rates_by_label) != len(rates):
        raise ValueError("runner SKU rates must use distinct runner labels")
    jobs_by_sku: dict[tuple[str, str], tuple[RunnerSkuRateV1, list[ObservedJobV1]]] = {}
    unpriced_minutes = 0
    unpriced_jobs = 0
    unpriced_rounding_waste = 0.0
    for job in costed:
        rate = matching_rate(job, rates, repository_private, jog_pricing=jog_pricing)
        if rate is None:
            unpriced_minutes += job.rounded_minutes or 0
            unpriced_rounding_waste += job.rounding_waste_seconds or 0.0
            unpriced_jobs += 1
            continue
        jobs_by_sku.setdefault((rate.sku, rate.runner_label), (rate, []))[1].append(job)

    by_sku: list[RunnerSkuCostV1] = []
    for sku in sorted(jobs_by_sku):
        rate, sku_jobs = jobs_by_sku[sku]
        assert rate.usd_per_minute is not None, "grouped SKU jobs must retain their resolved price"
        rounded_minutes = sum(job.rounded_minutes or 0 for job in sku_jobs)
        per_second = isinstance(rate, JogRate)
        rounding_waste = 0.0 if per_second else round(sum(job.rounding_waste_seconds or 0.0 for job in sku_jobs), 1)
        by_sku.append(
            RunnerSkuCostV1(
                sku=rate.sku,
                runner_label=rate.runner_label,
                usd_per_minute=rate.usd_per_minute,
                raw_runner_seconds=round(sum(job.wall_seconds or 0.0 for job in sku_jobs), 1),
                estimated_rounded_runner_minutes=rounded_minutes,
                rounding_waste_seconds=rounding_waste,
                estimated_cost_usd=rate.charge(sku_jobs) if per_second else rate.usd_per_minute * rounded_minutes,
            )
        )
    priced_total = sum((item.estimated_cost_usd for item in by_sku), start=Decimal(0))
    total_rounding_waste = round(
        sum(item.rounding_waste_seconds for item in by_sku) + unpriced_rounding_waste,
        1,
    )
    return RunnerCostV1(
        raw_runner_seconds=round(sum(job.wall_seconds or 0.0 for job in costed), 1),
        estimated_rounded_runner_minutes=sum(job.rounded_minutes or 0 for job in costed),
        rounding_waste_seconds=total_rounding_waste,
        billed_attempts=sorted({job.parent_run_attempt or job.run_attempt for job in costed}),
        by_sku=by_sku,
        unpriced_rounded_runner_minutes=unpriced_minutes,
        estimated_cost_usd=priced_total if (rates or costed) and unpriced_jobs == 0 else None,
    )


def _overlapping_runner_cost(
    overlapping_prior_runs: list[GitHubRunJobsV1],
    observed_at: datetime,
    runner_sku_rates: list[RunnerSkuRateV1],
    *,
    jog_pricing: JogPricingSetting = "auto",
) -> OverlappingRunnerCostV1:
    run_costs: list[OverlappingRunCostV1] = []
    for item in overlapping_prior_runs:
        observed_jobs = [_observe_job(job, item.run.created_at, observed_at) for job in item.jobs]
        run_costs.append(
            OverlappingRunCostV1(
                run_id=item.run.id,
                head_sha=item.run.head_sha,
                conclusion=item.run.conclusion,
                created_at=item.run.created_at,
                updated_at=item.run.updated_at,
                runner_cost=_runner_cost(
                    observed_jobs,
                    runner_sku_rates,
                    item.run.repository.private if item.run.repository else None,
                    jog_pricing=jog_pricing,
                ),
            )
        )
    priced_costs = [item.runner_cost.estimated_cost_usd for item in run_costs]
    all_runs_priced = bool(run_costs) and all(cost is not None for cost in priced_costs)
    return OverlappingRunnerCostV1(
        runs=run_costs,
        raw_runner_seconds=round(
            sum(item.runner_cost.raw_runner_seconds for item in run_costs),
            1,
        ),
        estimated_rounded_runner_minutes=sum(item.runner_cost.estimated_rounded_runner_minutes for item in run_costs),
        rounding_waste_seconds=round(
            sum(item.runner_cost.rounding_waste_seconds for item in run_costs),
            1,
        ),
        estimated_cost_usd=(
            sum((cost for cost in priced_costs if cost is not None), start=Decimal(0)) if all_runs_priced else None
        ),
    )


NO_GATE = (
    "no required gate was named, so the time-to-gate fields are null. Pass the required check's exact job "
    "name (CLI --gate, action required-gates-json). If the repository requires no check, "
    "name its aggregate job; `ci-esta adoption` lists the candidates."
)


def build_report(
    *,
    repository: str,
    pull_request_number: int | None,
    run: GitHubRunV1,
    latest_jobs: list[GitHubJobV1],
    billing_jobs: list[GitHubJobV1],
    commit_statuses: list[GitHubCommitStatusV1],
    gate_selectors: list[GateSelectorV1],
    observed_at: datetime,
    overlapping_prior_runs: list[GitHubRunJobsV1] | None = None,
    collection_errors: list[str] | None = None,
    repository_signals: list[RepositorySignalV1] | None = None,
    extensions: dict[str, JsonValue] | None = None,
    runner_sku_rates: list[RunnerSkuRateV1] | None = None,
    jog_pricing: JogPricingSetting = "auto",
    test_selection: BaseModel | None = None,
    lane_selection: BaseModel | None = None,
    job_dependencies: dict[str, list[str]] | None = None,
) -> CiObservabilityReportV1:
    errors = list(collection_errors or [])
    if not gate_selectors:
        errors.append(NO_GATE)

    # GitHub retains created_at across reruns. Waiting before a user requests a
    # rerun is not this attempt's queue time or critical-path execution.
    timeline_start = run.run_started_at if run.run_attempt > 1 else run.created_at
    latest = [_observe_job(job, timeline_start, observed_at) for job in latest_jobs]
    billing = [_observe_job(job, timeline_start, observed_at) for job in billing_jobs]
    timed_latest = [job for job in latest if job.wall_seconds is not None]
    gates = [_observe_gate(selector, latest_jobs, commit_statuses, run) for selector in gate_selectors]
    missing = [gate.identity for gate in gates if not gate.matched]
    if missing:
        errors.append(f"required gates were not observed: {', '.join(missing)}")

    longest = max(timed_latest, key=lambda item: (item.wall_seconds or 0.0, item.name), default=None)
    # One job without a creation time makes the maximum unknown, not the maximum of the rest.
    started = [job for job in latest if job.started_at is not None and job.conclusion != "skipped"]
    waited = max(started, key=lambda item: (item.queue_seconds or 0.0, item.name), default=None)
    if any(job.queue_seconds is None for job in started):
        waited = None
    rates = runner_sku_rates or []
    current_runner_cost = _runner_cost(
        billing,
        rates,
        run.repository.private if run.repository else None,
        jog_pricing=jog_pricing,
    )
    overlapping_runner_cost = _overlapping_runner_cost(
        overlapping_prior_runs or [],
        observed_at,
        rates,
        jog_pricing=jog_pricing,
    )
    first_job_started_at = min(
        (job.started_at for job in latest_jobs if job.started_at is not None and job.conclusion != "skipped"),
        default=None,
    )
    merge_ready_from_creation = _complete_merge_elapsed(
        gates,
        from_creation=True,
    )
    job_admission_delay = _elapsed(timeline_start, first_job_started_at)
    attempt_elapsed = _complete_merge_elapsed(gates, from_creation=run.run_attempt == 1)
    merge_ready_after_admission = (
        round(attempt_elapsed - job_admission_delay, 1)
        if attempt_elapsed is not None
        and job_admission_delay is not None
        and attempt_elapsed >= job_admission_delay
        else None
    )
    status = CollectionStatus.COMPLETE if not errors else CollectionStatus.PARTIAL

    return CiObservabilityReportV1(
        collection_status=status,
        collection_errors=errors,
        provenance=RunProvenanceV1(
            repository=repository,
            workflow_name=run.name,
            run_id=run.id,
            run_attempt=run.run_attempt,
            head_sha=run.head_sha,
            pull_request_number=pull_request_number,
            workflow_created_at=run.created_at,
            workflow_run_started_at=run.run_started_at,
            observed_at=observed_at,
        ),
        latest_attempt_jobs=latest,
        billing_jobs=billing,
        required_gates=gates,
        merge_ready_from_creation_seconds=merge_ready_from_creation,
        merge_ready_from_run_start_seconds=_complete_merge_elapsed(
            gates,
            from_creation=False,
        ),
        workflow_initial_queue_seconds=_elapsed(run.created_at, run.run_started_at) if run.run_attempt == 1 else None,
        workflow_job_admission_delay_seconds=job_admission_delay,
        merge_ready_after_job_admission_seconds=merge_ready_after_admission,
        longest_job_queue_seconds=waited.queue_seconds if waited is not None else None,
        longest_job_queue_name=waited.name if waited is not None else None,
        longest_latest_job_name=longest.name if longest is not None else None,
        longest_latest_job_seconds=longest.wall_seconds if longest is not None else None,
        runner_cost=current_runner_cost,
        overlapping_prior_runner_cost=overlapping_runner_cost,
        repository_signals=repository_signals or [],
        extensions=extensions or {},
        test_selection=test_selection,
        lane_selection=lane_selection,
        critical_path=analyze(timeline_start, latest_jobs, job_dependencies,
                              [next((job.name for job in latest_jobs if job.id == gate.observed_job_id),
                                    gate.identity) for gate in gates if gate.kind == GateKind.ACTIONS_JOB]) if job_dependencies else None,
    )


def build_unavailable_report(
    *,
    repository: str,
    run_id: int,
    run_attempt: int,
    head_sha: str,
    pull_request_number: int | None,
    observed_at: datetime,
    error: str,
    repository_signals: list[RepositorySignalV1] | None = None,
) -> CiObservabilityReportV1:
    return CiObservabilityReportV1(
        collection_status=CollectionStatus.UNAVAILABLE,
        collection_errors=[error],
        provenance=RunProvenanceV1(
            repository=repository,
            workflow_name=None,
            run_id=run_id,
            run_attempt=run_attempt,
            head_sha=head_sha,
            pull_request_number=pull_request_number,
            workflow_created_at=None,
            workflow_run_started_at=None,
            observed_at=observed_at,
        ),
        latest_attempt_jobs=[],
        billing_jobs=[],
        required_gates=[],
        merge_ready_from_creation_seconds=None,
        merge_ready_from_run_start_seconds=None,
        workflow_initial_queue_seconds=None,
        workflow_job_admission_delay_seconds=None,
        merge_ready_after_job_admission_seconds=None,
        longest_latest_job_name=None,
        longest_latest_job_seconds=None,
        runner_cost=RunnerCostV1(
            raw_runner_seconds=0.0,
            estimated_rounded_runner_minutes=0,
            rounding_waste_seconds=0.0,
            billed_attempts=[],
        ),
        overlapping_prior_runner_cost=OverlappingRunnerCostV1(
            runs=[],
            raw_runner_seconds=0.0,
            estimated_rounded_runner_minutes=0,
            rounding_waste_seconds=0.0,
        ),
        repository_signals=repository_signals or [],
    )


def _format_usd(value: Decimal) -> str:
    return format(value, "f")


def _gate_conclusion(report: CiObservabilityReportV1) -> str:
    if not report.required_gates or any(gate.conclusion is None for gate in report.required_gates):
        return "pending"
    if all(gate.conclusion == "success" for gate in report.required_gates):
        return "success"
    return "failure"


def sticky_snapshot(report: CiObservabilityReportV1) -> StickySnapshotV1:
    return StickySnapshotV1(
        run_id=report.provenance.run_id,
        run_attempt=report.provenance.run_attempt,
        completed_gates=sum(gate.completed_at is not None for gate in report.required_gates),
        gate_identities=tuple(sorted(f"{gate.kind}:{gate.identity}" for gate in report.required_gates)),
        observed_at=report.provenance.observed_at,
    )


def sticky_marker(key: str = "") -> str:
    """
    The hidden marker the sticky is found by: one sticky per pull request, or one per key.

    A repository whose observer reports several workflows keys each by workflow, so their reports
    do not overwrite one another. The key is reduced to a safe slug.
    """
    slug = re.sub(r"[^a-z0-9]+", "-", key.lower()).strip("-")
    return f"{STICKY_KEY_MARKER_PREFIX}{slug} -->" if slug else STICKY_MARKER


def _readiness(report: CiObservabilityReportV1) -> brand.Badge | None:
    """Configured CI gate completion, colored by status; None when no required gate is configured."""
    if not report.required_gates:
        return None
    gates = report.attempt_elapsed_seconds
    if gates is not None:
        return brand.Badge("CI gates passed", format_seconds(gates), brand.GREEN)
    label = _readiness_label(report)
    return brand.Badge("CI gates", label, brand.RED if label == "blocked" else brand.AMBER)


def _has_jog_skus(cost: RunnerCostV1) -> bool:
    return any(is_jog_sku(item.sku) for item in cost.by_sku)


def _all_jog_skus(cost: RunnerCostV1) -> bool:
    return bool(cost.by_sku) and cost.unpriced_rounded_runner_minutes == 0 and all(is_jog_sku(item.sku) for item in cost.by_sku)


def _runner_time_label(cost: RunnerCostV1) -> str:
    if _has_jog_skus(cost):
        return format_seconds(cost.raw_runner_seconds)
    return f"{cost.estimated_rounded_runner_minutes} min"


def _format_cost_badge_value(cost: RunnerCostV1) -> str:
    assert cost.estimated_cost_usd is not None
    amount = cost.estimated_cost_usd
    if not _has_jog_skus(cost):
        return f"${amount:.2f}"
    if amount == 0:
        return "$0.00"
    if amount >= Decimal("0.10"):
        return f"${amount:.2f}"
    if amount >= Decimal("0.01"):
        return f"${amount:.3f}"
    if amount >= Decimal("0.0001"):
        return f"${amount:.4f}"
    return f"${amount:.6f}"


def _cost_badges(report: CiObservabilityReportV1) -> list[brand.Badge]:
    if report.collection_status == CollectionStatus.UNAVAILABLE:
        return [brand.unavailable("runner"), brand.unavailable("est. cost")]
    cost = report.runner_cost
    badges = [brand.Badge("runner", _runner_time_label(cost), brand.GREY)]
    badges.append(
        brand.Badge("est. cost", _format_cost_badge_value(cost), brand.GREY)
        if cost.estimated_cost_usd is not None
        else brand.unavailable("est. cost")
    )
    return badges


def _work_badges(report: CiObservabilityReportV1) -> list[brand.Badge]:
    """One ordered vocabulary for every provider; missing evidence stays unknown."""
    selected, executed = brand.unavailable("selected"), execution_badge(report)
    if report.work_selection is not None:
        selected, provider_execution = work_selection.badges(report.work_selection)
        if provider_execution.value != "unavailable":
            executed = provider_execution
    if report.test_selection is not None or report.lane_selection is not None:
        section = report.test_selection if report.test_selection is not None else report.lane_selection
        figures = optional_selection.badges(section, lanes=report.test_selection is None)
        if figures:
            selected = figures[0]
    return [selected, executed, reuse_badge(report)]


def _check_status(report: CiObservabilityReportV1) -> str:
    """Only matched, successful required gates earn the green status pill."""
    gates = report.required_gates
    if any(gate.conclusion not in (None, "success") for gate in gates):
        label, color = "Required checks failed", brand.RED
    elif not gates:
        label, color = "Required checks unreported", brand.AMBER
    elif not all(gate.matched for gate in gates):
        label, color = "Required checks unavailable", brand.AMBER
    elif all(gate.conclusion == "success" for gate in gates):
        label, color = "✓ Required checks passed", brand.GREEN
    else:
        label, color = "Required checks running", brand.AMBER
    return brand.status_badge(label, color)


def _runner_summary(report: CiObservabilityReportV1) -> str:
    labels = sorted({label for job in report.latest_attempt_jobs for label in job.runner_labels})
    parts = ["Runners: " + ", ".join(markdown.code(label) for label in labels)] if labels else []
    if report.work_selection is not None:
        for decision in report.work_selection.decisions:
            execution = decision.execution
            if execution is None:
                continue
            capacity = []
            if execution.runner_label:
                capacity.append(markdown.code(execution.runner_label))
            if execution.cpu_count is not None:
                capacity.append(f"{execution.cpu_count} visible CPUs")
            if execution.worker_limit is not None:
                capacity.append(f"{execution.worker_limit} worker limit")
            if capacity:
                parts.append(f"{markdown.inline(decision.name)}: " + " · ".join(capacity))
    return "  \n".join(parts)


def _header(report: CiObservabilityReportV1) -> list[str]:
    """The banner, then one line of badges: readiness, what ran and saved, and what it cost."""
    provenance = report.provenance
    verdict = [item for item in [_readiness(report)] if item is not None]
    verdict.extend(_work_badges(report))
    workflow = f"{markdown.inline(provenance.workflow_name)} · " if provenance.workflow_name else ""
    return [
        brand.banner(),
        "",
        " ".join(brand.badge(item) for item in [*verdict, *_cost_badges(report)]),
        "",
        f"{_check_status(report)} {workflow}{markdown.code(provenance.head_sha[:7])} · attempt {provenance.run_attempt} · "
        f"{report.collection_status.value} snapshot",
        "",
        _runner_summary(report),
        "",
        "---",
        "",
    ]


def render_markdown(report: CiObservabilityReportV1, marker: str = STICKY_MARKER) -> str:
    """
    The sticky: a branded verdict, the selection sections there are, then latency and cost.

    With a selection section the latency report folds into one closed expander, so the sticky
    reads as the section an author acts on, with timings and cost one click away.
    """
    selection_details = []
    if report.work_selection is not None:
        selection_details.append(work_selection.render_work_selection(report.work_selection))
    if report.test_selection is not None:
        selection_details.append(optional_selection.render(report.test_selection, report.provenance.repository))
    if report.lane_selection is not None:
        selection_details.append(optional_selection.render(report.lane_selection, report.provenance.repository, lanes=True))
    sections = [markdown.report_section("Selection and execution",
                [],
                ["Selected is the plan; executed is observed; reused requires a receipt. Units can differ.", "",
                 "When executed is shown in jobs, it counts started jobs in this attempt and includes setup, checks and reporting. "
                 "Measured shards count child processes, including failed ones; neither count asserts test success.", "",
                 *(selection_details or ["No selection plan was recorded. Execution uses the available observations above."])],
                metrics=_work_badges(report))]
    impact = [render_impact(report.measured_impact, report.provenance.repository)] if report.measured_impact else []
    attempts = []
    if len(report.runner_cost.billed_attempts) > 1:
        current = sum(job.wall_seconds or 0 for job in report.billing_jobs
                      if (job.parent_run_attempt or job.run_attempt) == report.provenance.run_attempt)
        prior = report.runner_cost.raw_runner_seconds - current
        attempts = [f"Latest attempt: **{format_seconds(current)} runner time**. "
                    f"Earlier attempts: **{format_seconds(prior)}**. "
                    "The runner badge includes all attempts; CI gates passed describes the latest attempt.", ""]
    sharding = render_sharding(report)
    from ci_esta.ci_observability import allocation, jog
    sections += allocation.section(report.billing_jobs)
    sections += jog.render_jog_section(report.billing_jobs, report.jog_advice)
    cost_note = (
        "Jog runners are billed by the second; cost is an estimate before free minutes and credits."
        if _all_jog_skus(report.runner_cost)
        else (
            "Jog runners are billed by the second; GitHub runners use per-job minute rounding. Cost is an estimate."
            if _has_jog_skus(report.runner_cost)
            else "Runner minutes use per-job rounding; cost is an estimate."
        )
    )
    sections += [render_avoided_work(report), *([sharding] if sharding else []),
                 markdown.report_section("CI time and cost", [],
                                         ["Configured CI gates only. Reviews, draft status, conflicts and deployment decisions are not assessed.", "",
                                          cost_note, "",
                                          *attempts, *impact, *_latency_lines(report)],
                                         metrics=[_readiness(report) or brand.unavailable("CI gates passed"),
                                                  *_cost_badges(report)])]
    body = "\n---\n\n".join(sections)
    return "\n".join([*_header(report), body, "", "---", "", *_footer(report, marker)])


def _footer(report: CiObservabilityReportV1, marker: str = STICKY_MARKER) -> list[str]:
    run = report.provenance.run_id
    return [
        "<sub>Savings across selection, reuse, and caching are not additive.</sub><br>",
        f"<sub>{brand.mark()} [{brand.CI_ESTA}]({brand.CI_ESTA_URL}) · {brand.TAGLINE}</sub><br>",
        f"{SNAPSHOT_MARKER_PREFIX}{sticky_snapshot(report).model_dump_json()} -->",
        marker,
        f"<sub>[Reading this report]({brand.CI_ESTA_DOCS_URL}) "
        f"· [run {run}](https://github.com/{report.provenance.repository}/actions/runs/{run}) "
        f"· schema `{report.schema_version}`</sub>",
    ]


def _readiness_label(report: CiObservabilityReportV1) -> str:
    if report.collection_status == CollectionStatus.UNAVAILABLE:
        return "timing unavailable"
    return (
        "blocked"
        if any(gate.conclusion not in (None, "success") for gate in report.required_gates)
        else "gates running"
    )


def _latency_table(report: CiObservabilityReportV1) -> list[str]:
    """One row with the numbers a reader looks for; the rest of the section is detail."""
    cost = report.runner_cost
    gates = report.attempt_elapsed_seconds
    admission = report.workflow_job_admission_delay_seconds
    longest, longest_name = report.longest_latest_job_seconds, report.longest_latest_job_name
    columns = [
        ("Workflow", ":--", markdown.cell(report.provenance.workflow_name or "")),
        ("CI gates passed", "--:", format_seconds(gates) if gates is not None else _readiness_label(report)),
        ("First runner", "--:", f"after {format_seconds(admission)}" if admission is not None else ""),
        (
            "Longest runner wait",
            ":--",
            f"{markdown.cell(report.longest_job_queue_name)} · {format_seconds(report.longest_job_queue_seconds)}"
            if report.longest_job_queue_seconds and report.longest_job_queue_name is not None
            else "",
        ),
        (
            "Longest job",
            ":--",
            f"{markdown.cell(longest_name)} · {format_seconds(longest)}"
            if longest is not None and longest_name is not None
            else "",
        ),
        ("Runner time", "--:", _runner_time_label(cost)),
        ("Cost", "--:", f"${_format_usd(cost.estimated_cost_usd)}" if cost.estimated_cost_usd is not None else "—"),
    ]
    shown = [column for column in columns if column[2]]
    return [
        "| " + " | ".join(header for header, _, _ in shown) + " |",
        "|" + "|".join(align for _, align, _ in shown) + "|",
        "| " + " | ".join(value for _, _, value in shown) + " |",
        "",
    ]


def _critical_path(report: CiObservabilityReportV1) -> list[str]:
    path = report.critical_path
    if path is None:
        return []
    if path.status != "complete":
        return [f"Critical path unavailable: {markdown.cell(path.reason)}", ""]
    return [
        "### Critical path",
        "",
        f"Observed dependency chain ({format_seconds(path.elapsed_seconds)}): "
        + " → ".join(markdown.cell(name) for name in path.observed_path),
        "",
        f"Execution-only CPM ({format_seconds(path.execution_seconds)}): "
        + " → ".join(markdown.cell(name) for name in path.execution_path),
        "",
        "| Job | Execution (s) | Delay after prerequisites (s) | Execution slack (s) |",
        "| --- | ---: | ---: | ---: |",
        *[f"| {markdown.cell(n.name)} | {n.execution_seconds:g} | {n.delay_seconds:g} | {n.slack_seconds:g} |"
          for n in path.nodes],
        "",
        "Delay includes scheduling, runner admission and other waits; it is not isolated queue time. "
        "Execution CPM holds measured durations constant and excludes those delays. "
        "The declared DAG must cover every prerequisite; this analysis does not assert validation success.",
        "",
    ]


def _overlap(report: CiObservabilityReportV1) -> list[str]:
    cost, overlap = report.runner_cost, report.overlapping_prior_runner_cost
    if not overlap.runs:
        return []
    combined_minutes = cost.estimated_rounded_runner_minutes + overlap.estimated_rounded_runner_minutes
    combined_raw_minutes = (cost.raw_runner_seconds + overlap.raw_runner_seconds) / 60
    run_word = "run" if len(overlap.runs) == 1 else "runs"
    lines = [
        f"> Cross-run overlap: **{len(overlap.runs)} prior same-PR/workflow {run_word}** "
        f"overlapped this run's creation and consumed an estimated "
        f"**{overlap.estimated_rounded_runner_minutes} rounded min** "
        f"({overlap.raw_runner_seconds / 60:.1f} raw min). "
        f"Combined observed estimate: **{combined_minutes} rounded min** "
        f"from **{combined_raw_minutes:.1f} raw min**.",
        "> These are separate run IDs and are not included in this run's runner time.",
    ]
    if cost.estimated_cost_usd is not None and overlap.estimated_cost_usd is not None:
        combined_cost = cost.estimated_cost_usd + overlap.estimated_cost_usd
        lines.append(f"> Combined observed cost from configured rates: **${_format_usd(combined_cost)}**.")
    rows = [
        f"| [run {item.run_id}](https://github.com/{report.provenance.repository}/actions/runs/{item.run_id}) | "
        f"{markdown.cell(item.conclusion or 'active')} | "
        f"{item.runner_cost.raw_runner_seconds / 60:.1f} min | "
        f"{item.runner_cost.estimated_rounded_runner_minutes} |"
        for item in overlap.runs
    ]
    return [
        *lines,
        "",
        *_details(
            "Overlapping prior-run estimate",
            [
                "| prior run | conclusion | raw | rounded min |",
                "|---|---|--:|--:|",
                *rows,
                "",
                "_Overlap means the prior run's observed lifetime crossed this run's creation; "
                "the API does not expose concurrency-group causality._",
            ],
        ),
    ]


def _cost_details(report: CiObservabilityReportV1) -> list[str]:
    cost = report.runner_cost
    has_jog = _has_jog_skus(cost)
    all_jog = _all_jog_skus(cost)
    jog_labels = {item.runner_label for item in cost.by_sku if is_jog_sku(item.sku)}
    jog_rates_by_label = {item.runner_label: item.usd_per_minute for item in cost.by_sku if is_jog_sku(item.sku)}
    billed_seconds = cost.estimated_rounded_runner_minutes * 60
    waste_percent = (cost.rounding_waste_seconds / billed_seconds * 100) if billed_seconds else 0.0
    if all_jog:
        body = [
            f"Observed runner time: **{format_seconds(cost.raw_runner_seconds)}** "
            f"(**{cost.raw_runner_seconds:g}s** billed per second; "
            f"GitHub-equivalent minute ceiling would be **{cost.estimated_rounded_runner_minutes} rounded min**).",
            "",
        ]
    elif has_jog:
        body = [
            f"Observed runner time: **{format_seconds(cost.raw_runner_seconds)}** "
            f"(**{cost.raw_runner_seconds:g}s** raw; **{cost.estimated_rounded_runner_minutes} rounded min** ceiling, "
            f"**{cost.rounding_waste_seconds / 60:.1f} min** rounding on minute-billed jobs).",
            "",
        ]
    else:
        body = [
            f"Estimated runner usage for this run: **{cost.estimated_rounded_runner_minutes} rounded min** "
            f"from **{cost.raw_runner_seconds / 60:.1f} raw min**; **{cost.rounding_waste_seconds / 60:.1f} min "
            f"({waste_percent:.0f}%)** is per-job rounding.",
            "",
        ]
    if cost.by_sku:
        has_github_catalog = any(item.sku.startswith(("github_20261024_", "github_public_")) for item in cost.by_sku)
        configured = not any(is_catalog_sku(item.sku) for item in cost.by_sku)
        if has_jog:
            sku_header = "| runner SKU | usage | USD/min | estimated cost |"
            sku_rows = [
                f"| {markdown.cell(item.sku)} | "
                f"{format_seconds(item.raw_runner_seconds) + ' (per-second)' if is_jog_sku(item.sku) else f'{item.estimated_rounded_runner_minutes} rounded min'} | "
                f"${_format_usd(item.usd_per_minute)} | ${_format_usd(item.estimated_cost_usd)} |"
                for item in cost.by_sku
            ]
        else:
            sku_header = "| runner SKU | rounded min | USD/min | estimated cost |"
            sku_rows = [
                f"| {markdown.cell(item.sku)} | {item.estimated_rounded_runner_minutes} | "
                f"${_format_usd(item.usd_per_minute)} | ${_format_usd(item.estimated_cost_usd)} |"
                for item in cost.by_sku
            ]
        body += [
            (f"Estimated runner cost at {'configured' if configured else 'recorded'} rates: "
             f"**${_format_usd(cost.estimated_cost_usd)}**." if cost.estimated_cost_usd is not None else
             "Priced runner usage below is a partial estimate; the total is withheld until every timed job is priced."),
            "",
            sku_header,
            "|---|--:|--:|--:|",
            *sku_rows,
            "",
        ]
        notes: list[str] = []
        if has_github_catalog:
            notes.append(
                f"Hosted runner rates: [GitHub pricing]({PRICING_URL}), verified 2026-10-24. "
                "List-price estimates are before included minutes, discounts and taxes; they are not an invoice. "
                "Known public repositories use the free standard-runner rate; larger runners remain billable. "
                "Explicit configured rates take precedence."
            )
        if has_jog:
            notes.append(
                f"Jog runner rates: [Jog pricing]({JOG_PRICING_URL}), verified 2026-12-20. "
                "Billed per second before free minutes and credits; each job rounds up to one microdollar "
                "(authoritative Jog API charges are used when collected). Explicit configured rates take precedence."
            )
        if notes:
            body += [" ".join(notes), ""]
    if cost.unpriced_rounded_runner_minutes:
        body += [
            f"_Exact dollar cost withheld: {cost.unpriced_rounded_runner_minutes} rounded runner min "
            "did not resolve to a known GitHub or Jog SKU or an explicit price. "
            "Set `runner-sku-rates-json` to map custom labels to catalog SKUs or provide `usd_per_minute`._",
            "",
        ]
    if len(cost.billed_attempts) > 1:
        body += [f"_Includes workflow attempts: {', '.join(str(item) for item in cost.billed_attempts)}._", ""]
    if all_jog:
        from ci_esta.ci_observability.pricing import JOG_RATES

        body += ["| job | runner labels | runner / group | attempt | wall | est. cost |",
                 "|---|---|---|--:|--:|--:|"]
        for job in sorted(
            (item for item in report.billing_jobs if item.wall_seconds is not None),
            key=lambda item: (item.wall_seconds or 0.0, item.name),
            reverse=True,
        ):
            labels = ", ".join(markdown.cell(markdown.code(label)) for label in job.runner_labels) or "unavailable"
            runner = " / ".join(markdown.cell(markdown.code(value)) for value in
                                (job.runner_name, job.runner_group_name) if value) or "unavailable"
            name = markdown.cell(job.name)
            if job.source_run_id:
                url = f"https://github.com/{report.provenance.repository}/actions/runs/{job.source_run_id}/job/{job.job_id}"
                name = f"[{name}]({url})"
            label = job.runner_labels[0] if len(job.runner_labels) == 1 else ""
            if job.jog_telemetry is not None:
                job_cost = f"${_format_usd(job.jog_telemetry.billed_cost_usd)}"
            elif label in JOG_RATES:
                job_cost = f"${_format_usd(JOG_RATES[label].charge_job(job))}"
            elif label in jog_rates_by_label and job.wall_seconds is not None:
                job_cost = f"${_format_usd((Decimal(str(job.wall_seconds)) * jog_rates_by_label[label] / 60).quantize(Decimal('0.000001')))}"
            else:
                job_cost = "—"
            body.append(
                f"| {name} | {labels} | {runner} | {job.parent_run_attempt or job.run_attempt} | "
                f"{job.wall_seconds or 0.0:.0f}s | {job_cost} |"
            )
        body += [
            "",
            "_The Jog billing ledger is authoritative; per-second estimates round each job up to one microdollar._",
        ]
    else:
        body += ["| job | runner labels | runner / group | attempt | wall | rounded min | save 1 min | headroom |",
                 "|---|---|---|--:|--:|--:|--:|--:|"]
        for job in sorted(
            (item for item in report.billing_jobs if item.rounded_minutes is not None),
            key=lambda item: (item.rounded_minutes or 0, item.wall_seconds or 0.0, item.name),
            reverse=True,
        ):
            is_job_jog = len(job.runner_labels) == 1 and job.runner_labels[0] in jog_labels
            save = "per-second" if is_job_jog else ("remove/consolidate" if job.rounded_minutes == 1 else f"{job.seconds_to_save_minute or 0.0:.0f}s")
            headroom = "—" if is_job_jog else f"{job.seconds_until_next_minute or 0.0:.0f}s"
            labels = ", ".join(markdown.cell(markdown.code(label)) for label in job.runner_labels) or "unavailable"
            runner = " / ".join(markdown.cell(markdown.code(value)) for value in
                                (job.runner_name, job.runner_group_name) if value) or "unavailable"
            name = markdown.cell(job.name)
            if job.source_run_id:
                url = f"https://github.com/{report.provenance.repository}/actions/runs/{job.source_run_id}/job/{job.job_id}"
                name = f"[{name}]({url})"
            body.append(
                f"| {name} | {labels} | {runner} | {job.parent_run_attempt or job.run_attempt} | {job.wall_seconds or 0.0:.0f}s | "
                f"{job.rounded_minutes} | {save} | {headroom} |"
            )
        body += [
            "",
            "_The organization billing ledger is authoritative; minute-billed estimates apply "
            "a per-job minute ceiling to GitHub timestamps._",
        ]
    return _details("Runner minutes and cost by runner and job", body)


def _step_details(report: CiObservabilityReportV1) -> list[str]:
    if not report.latest_attempt_jobs:
        return []
    rows = []
    for job in sorted(report.latest_attempt_jobs, key=lambda item: item.wall_seconds or 0, reverse=True):
        slowest = max(
            (step for step in job.steps if step.wall_seconds is not None),
            key=lambda step: step.wall_seconds or 0,
            default=None,
        )
        url = f"https://github.com/{report.provenance.repository}/actions/runs/{report.provenance.run_id}/job/{job.job_id}"
        job_name = markdown.cell(markdown.code(job.name))
        step_name = markdown.cell(markdown.code(slowest.name)) if slowest else "unavailable"
        wall = f"{job.wall_seconds:.0f}s ({job.timing_status.value})" if job.wall_seconds is not None else "unavailable"
        step_wall = f"{slowest.wall_seconds:.0f}s ({slowest.timing_status.value})" if slowest else "unavailable"
        if job.conclusion == "skipped":
            wall = step_name = step_wall = "not run"
        rows.append(f"| [{job_name}]({url}) | {markdown.cell(job.conclusion or job.status)} | {wall} | {step_name} | {step_wall} |")
    return _details("Slowest step in each job", [
        "| job | result | job time | slowest timed step | step time |",
        "|---|---|--:|---|--:|",
        *rows,
        "",
        "_Latest attempt only. All observed steps are retained in the JSON report. "
        "Unavailable timestamps are not zero; accrued time is measured at the snapshot. "
        "Step times explain job time and are not added to runner usage._",
    ])


def _prerequisites(report: CiObservabilityReportV1) -> list[str]:
    rows = [
        f"| {markdown.cell(gate.display_name)} | "
        f"{markdown.cell(prerequisite.display_name or prerequisite.job_id)} | {markdown.cell(prerequisite.result)} |"
        for gate in report.required_gates
        for prerequisite in gate.direct_prerequisites
    ]
    if not rows:
        return []
    return _details(
        "Required gates and their direct prerequisites",
        [
            "| gate | direct prerequisite | result |",
            "|---|---|---|",
            *rows,
            "",
            "_These are consumer-exported direct edges, not a reconstructed transitive DAG or a causal critical path._",
        ],
    )


def _details(summary: str, body: list[str]) -> list[str]:
    return ["<details>", f"<summary>{summary}</summary>", "", *body, "", "</details>", ""]


def _latency_lines(report: CiObservabilityReportV1) -> list[str]:
    """
    Latency and cost: one summary row, the timeline, then detail behind expanders.

    The pytest timing signal is left out beside a test-selection section, which shows the same
    wall and test time in its own summary row.
    """
    signals = [
        signal
        for signal in report.repository_signals
        if signal.key not in {PYTEST_TIMING_SIGNAL, "mean_docker_cache_hit"}
    ]
    if report.collection_status == CollectionStatus.UNAVAILABLE:
        return [
            "CI timing and cost are unavailable; no runner usage estimate is shown.",
            "",
            *(f"_{markdown.inline(signal.label)}: {markdown.inline(signal.value)}._" for signal in signals),
            "",
            "> Collection unavailable: " + "; ".join(markdown.inline(error) for error in report.collection_errors),
        ]
    lines = [
        *_latency_table(report),
        *_overlap(report),
        *_details("Timeline and critical path", [*render_timeline(report), *_critical_path(report)]),
        *_cost_details(report),
        *_step_details(report),
        *_prerequisites(report),
        *(f"_{markdown.inline(signal.label)}: {markdown.inline(signal.value)}._" for signal in signals),
        *([""] if signals else []),
    ]
    if report.collection_errors:
        lines.append("> Partial snapshot: " + "; ".join(report.collection_errors))
    while lines and not lines[-1]:
        lines.pop()
    return lines


def render_prometheus(report: CiObservabilityReportV1) -> str:
    conclusion = _gate_conclusion(report)
    labels = f'gate_conclusion="{conclusion}",schema_version="v1"'
    values = [
        ("ci_merge_ready_from_creation_seconds", report.merge_ready_from_creation_seconds),
        ("ci_merge_ready_from_run_start_seconds", report.merge_ready_from_run_start_seconds),
        ("ci_workflow_initial_queue_seconds", report.workflow_initial_queue_seconds),
        (
            "ci_workflow_job_admission_delay_seconds",
            report.workflow_job_admission_delay_seconds,
        ),
        (
            "ci_merge_ready_after_job_admission_seconds",
            report.merge_ready_after_job_admission_seconds,
        ),
        ("ci_longest_latest_job_seconds", report.longest_latest_job_seconds),
        ("ci_longest_job_queue_seconds", report.longest_job_queue_seconds),
        ("ci_raw_runner_seconds", report.runner_cost.raw_runner_seconds),
        (
            "ci_estimated_rounded_runner_minutes",
            float(report.runner_cost.estimated_rounded_runner_minutes),
        ),
        ("ci_rounding_waste_seconds", report.runner_cost.rounding_waste_seconds),
        (
            "ci_estimated_runner_cost_usd",
            float(report.runner_cost.estimated_cost_usd) if report.runner_cost.estimated_cost_usd is not None else None,
        ),
        (
            "ci_overlapping_prior_run_count",
            float(len(report.overlapping_prior_runner_cost.runs)),
        ),
        (
            "ci_overlapping_prior_raw_runner_seconds",
            report.overlapping_prior_runner_cost.raw_runner_seconds,
        ),
        (
            "ci_overlapping_prior_estimated_rounded_runner_minutes",
            float(report.overlapping_prior_runner_cost.estimated_rounded_runner_minutes),
        ),
    ]
    lines: list[str] = []
    for metric, value in values:
        if value is None:
            continue
        lines.append(f"# TYPE {metric} gauge")
        lines.append(f"{metric}{{{labels}}} {float(value)}")
    from ci_esta.ci_observability import allocation, jog
    lines.extend(allocation.metrics(report.billing_jobs))
    lines.extend(jog.render_jog_prometheus(report.billing_jobs))
    return "\n".join(lines) + "\n"
