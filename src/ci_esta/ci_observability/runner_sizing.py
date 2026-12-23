"""Runner sizing presentation, P=10% net-gain gating, and typed integration seam.

Concurrent telemetry, phase-extraction, and sizing engines supply structured evidence
via ``report.extensions["ci-esta.runner-sizing"]`` (``RunnerSizingEvidenceV1``).
This module owns sticky presentation ONLY: it stays independent of runner-provider
catalogs and pricing engines, enforces the P=10% unrounded net-gain gate and
failure/OOM guards, and renders a pure factual fallback from generic ``cpu_allocation``
observations when no sizing-owner opportunity is available.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ci_esta.ci_observability import markdown
from ci_esta.ci_observability._bars import percent_bar, short_job_name
from ci_esta.ci_observability.enrichment.primitives import format_seconds
from ci_esta.ci_observability.providers import evidence_jobs, read_evidence
from ci_esta.ci_observability.workload import JobWorkload, workload_jobs
from ci_esta.measurements import WorkloadActivity

if TYPE_CHECKING:
    from ci_esta.ci_observability.models import CiObservabilityReportV1, ObservedJobV1
    from ci_esta.ci_observability.providers import JobEvidence

RUNNER_SIZING_EXTENSION = "ci-esta.runner-sizing"

#: Inclusive minimum estimated NET gain (%) for an affected job after overhead.
#: INVARIANT: No optimization opportunity is surfaced anywhere (summary or expanded
#: details) below this unrounded threshold. Enforced in ``meets_opportunity_threshold``.
MIN_OPPORTUNITY_NET_GAIN_PCT = Decimal("10")

#: Minimum fraction of occupied duration covered by CPU samples for non-sparse findings.
MIN_COMPLETE_COVERAGE_RATIO = 0.5

#: Peak-to-reserved ratio at or above which a phase/job is near its CPU ceiling.
NEAR_LIMIT_PEAK_RATIO = 0.85

#: Sustained average-to-reserved ratio at or above which a job/phase is clearly well-utilized
#: even when its peak is also near the ceiling.
HIGH_AVG_UTILIZATION_RATIO = 0.65

#: Average-to-reserved ratio at or above which a job/phase is well-utilized.
WELL_UTILIZED_AVG_RATIO = 0.5

JobIdentity = tuple[Literal["id"], int] | tuple[Literal["name"], str]


@dataclass(frozen=True)
class _CollectedSizingInputs:
    phases: list[PhaseCpuSummaryV1]
    earlier_jobs: list[ObservedJobV1]
    latest_jobs: list[ObservedJobV1]
    opportunities: list[SizingOpportunityV1]
    kills_by_job: dict[int, int]
    provider_jobs: dict[int, JobEvidence]
    ambiguous: set[str]


class SavingsBasis(StrEnum):
    """Provenance of a runner-sizing cost or runtime saving claim."""

    MEASURED = "measured"
    MODELED = "modeled"
    EQUAL_TIME_PRICE = "equal_time_price"


class PhaseCpuSummaryV1(BaseModel):
    """One factual job or job-phase CPU observation row for Runner sizing."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    job_id: int | None = None
    job_name: str = Field(min_length=1, max_length=300)
    run_attempt: int | None = Field(default=None, ge=1)
    phase: str | None = Field(default=None, min_length=1, max_length=120)
    #: Optional explicit display subject supplied by workload evidence (e.g. "Tests");
    #: never inferred from job/phase names alone.
    subject: str | None = Field(default=None, min_length=1, max_length=120)
    pool: str | None = Field(default=None, min_length=1, max_length=128)
    reserved_cores: float = Field(gt=0)
    avg_cores: float | None = Field(default=None, ge=0)
    peak_cores: float | None = Field(default=None, ge=0)
    covered_seconds: float | None = Field(default=None, ge=0)
    occupied_seconds: float | None = Field(default=None, gt=0)
    note: str | None = Field(default=None, max_length=200)
    failed: bool = False

    @property
    def label(self) -> str:
        return f"{self.job_name} {self.phase}" if self.phase else self.job_name

    @property
    def identity(self) -> JobIdentity:
        return ("id", self.job_id) if self.job_id is not None else ("name", self.job_name.lower())


class SizingOpportunityV1(BaseModel):
    """Structured sizing evaluation for one affected job from a sizing owner.

    The presentation layer enforces the P=10% unrounded net-gain gate and failure/OOM
    guards on every opportunity before rendering summary or expanded findings.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    job_id: int | None = None
    job_name: str = Field(min_length=1, max_length=300)
    run_attempt: int | None = Field(default=None, ge=1)
    current_pool: str | None = Field(default=None, min_length=1, max_length=128)
    recommended_pool: str | None = Field(default=None, min_length=1, max_length=128)
    estimated_net_gain_pct: Decimal | None = None
    supported_cost_saving_pct: Decimal | None = None
    basis: SavingsBasis = SavingsBasis.MODELED
    summary_measurement: str | None = Field(default=None, max_length=240)
    failed: bool = False
    blocked_reason: str | None = Field(default=None, max_length=160)

    @property
    def identity(self) -> JobIdentity:
        return ("id", self.job_id) if self.job_id is not None else ("name", self.job_name.lower())


class RunnerSizingEvidenceV1(BaseModel):
    """Optional integration seam stored at ``report.extensions["ci-esta.runner-sizing"]``."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    schema_version: Literal["ci-esta/runner-sizing/v1"] = "ci-esta/runner-sizing/v1"
    phases: list[PhaseCpuSummaryV1] = Field(default_factory=list)
    opportunities: list[SizingOpportunityV1] = Field(default_factory=list)
    headline_detail: str | None = Field(default=None, max_length=240)


def _to_decimal(value: Decimal | float | int | None) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return Decimal(str(value))
    if isinstance(value, int):
        return Decimal(value)
    return value if value.is_finite() else None


def meets_opportunity_threshold(net_gain_pct: Decimal | float | None) -> bool:
    """Return True iff unrounded net gain (%) is >= P=10% (inclusive)."""
    value = _to_decimal(net_gain_pct)
    return value is not None and value >= MIN_OPPORTUNITY_NET_GAIN_PCT


def equal_time_price_saving_pct(current_rate: Decimal, target_rate: Decimal) -> Decimal | None:
    """Exact unrounded % cost delta between two list rates at unchanged runtime."""
    if current_rate <= 0 or target_rate < 0 or target_rate >= current_rate:
        return None
    return (current_rate - target_rate) / current_rate * Decimal(100)


def format_up_to_pct(pct: Decimal) -> str:
    """Floor a verified >=10% upper bound to a whole percent so we never overstate it."""
    return f"up to {int(pct)}%"


def read_runner_sizing_evidence(report: CiObservabilityReportV1) -> RunnerSizingEvidenceV1 | None:
    raw = report.extensions.get(RUNNER_SIZING_EXTENSION)
    if not isinstance(raw, dict):
        return None
    try:
        return RunnerSizingEvidenceV1.model_validate(raw)
    except ValidationError:
        return None


def _effective_attempt(job: ObservedJobV1) -> int:
    return job.parent_run_attempt or job.run_attempt


def _job_failed(job: ObservedJobV1) -> bool:
    return job.conclusion not in (None, "success")


def _format_cores(value: float) -> str:
    return f"{value:g}"


def _format_cpu_ratio(avg: float | None, reserved: float) -> str:
    reserved_text = _format_cores(reserved)
    return f"{avg:.1f} / {reserved_text}" if avg is not None else f"unknown / {reserved_text}"


def _format_peak(peak: float | None) -> str:
    return f"{peak:.1f}" if peak is not None else "unknown"


def _native_rows(job: ObservedJobV1, evidence: JobEvidence, workload: JobWorkload | None) -> list[PhaseCpuSummaryV1]:
    """Show the longest measured step and peak CPU step without guessing their purpose."""
    allocation = job.cpu_allocation
    if (
        allocation is None
        or evidence.job_id != job.job_id
        or evidence.run_attempt != job.run_attempt
        or evidence.source_run_id != job.source_run_id
    ):
        return []
    steps = {step.number: step for step in job.steps if step.conclusion == "success" and step.wall_seconds}
    measured = [row for row in evidence.step_resources() if row.step_number in steps and row.measured_seconds > 0]
    if not measured:
        return []
    longest = max(measured, key=lambda row: row.measured_seconds)
    busiest = max(measured, key=lambda row: row.peak_cores or 0.0)
    if longest is busiest or busiest.peak_cores is None:
        return []
    # CPU describes the whole step, even if a proven operation filled only part of it.
    labels = {step.number: step.name[:120] or f"Step {step.number}" for step in steps.values()}
    if workload is not None and workload.run_attempt == job.run_attempt:
        for step in workload.steps:
            if step.step_number not in labels or step.activity in (None, WorkloadActivity.SHARD_PROCESSES):
                continue
            name = labels[step.step_number]
            activity = step.activity.value.replace("_", " ")
            if activity not in name.casefold():
                labels[step.step_number] = f"{name[:90]} (includes {activity})"
    return [
        PhaseCpuSummaryV1(
            job_id=job.job_id, job_name=job.name, run_attempt=_effective_attempt(job),
            phase=labels[row.step_number],
            pool=allocation.pool, reserved_cores=allocation.cores,
            avg_cores=row.avg_cores, peak_cores=row.peak_cores,
            covered_seconds=row.measured_seconds, occupied_seconds=steps[row.step_number].wall_seconds,
        )
        for row in (longest, busiest)
    ]


def _ambiguous_names(jobs: list[ObservedJobV1], phases: list[PhaseCpuSummaryV1]) -> set[str]:
    """Job names shared by 2+ distinct job IDs (e.g. matrix entries or retries) cannot match by name."""
    ids_by_name: dict[str, set[int]] = {}
    for job in jobs:
        ids_by_name.setdefault(job.name.lower(), set()).add(job.job_id)
    for phase in phases:
        if phase.job_id is not None:
            ids_by_name.setdefault(phase.job_name.lower(), set()).add(phase.job_id)
    return {name for name, ids in ids_by_name.items() if len(ids) > 1}


def _match_opportunity(
    phase: PhaseCpuSummaryV1,
    opp_by_id: dict[int, SizingOpportunityV1],
    opp_by_name_only: dict[str, SizingOpportunityV1],
    ambiguous: set[str],
) -> SizingOpportunityV1 | None:
    """Match by exact job_id first; never cross-match disagreeing job IDs or ambiguous names."""
    if phase.job_id is not None:
        if phase.job_id in opp_by_id:
            return opp_by_id[phase.job_id]
        lowered = phase.job_name.lower()
        return None if lowered in ambiguous else opp_by_name_only.get(lowered)
    lowered = phase.job_name.lower()
    if lowered in ambiguous:
        return None
    if lowered in opp_by_name_only:
        return opp_by_name_only[lowered]
    id_matches = [opp for opp in opp_by_id.values() if opp.job_name.lower() == lowered]
    return id_matches[0] if len(id_matches) == 1 else None


def _phase_failed(
    phase: PhaseCpuSummaryV1,
    failed_ids: set[int],
    failed_unambiguous_names: set[str],
    ambiguous: set[str],
) -> bool:
    if phase.failed:
        return True
    if phase.job_id is not None:
        return phase.job_id in failed_ids
    lowered = phase.job_name.lower()
    return lowered not in ambiguous and lowered in failed_unambiguous_names


def _phase_memory_kills(
    phase: PhaseCpuSummaryV1,
    kills_by_job: dict[int, int],
    kills_unambiguous_names: dict[str, int],
    ambiguous: set[str],
) -> int:
    if phase.job_id is not None:
        return kills_by_job.get(phase.job_id, 0)
    lowered = phase.job_name.lower()
    return 0 if lowered in ambiguous else kills_unambiguous_names.get(lowered, 0)


def _coverage_ratio(phase: PhaseCpuSummaryV1) -> float | None:
    if phase.covered_seconds is None or phase.occupied_seconds is None:
        return None
    return min(phase.covered_seconds, phase.occupied_seconds) / phase.occupied_seconds


def _is_eligible_opportunity(
    opp: SizingOpportunityV1,
    job_phases: list[PhaseCpuSummaryV1],
    failed_ids: set[int],
    failed_unambiguous_names: set[str],
    kills_by_job: dict[int, int],
    kills_unambiguous_names: dict[str, int],
    ambiguous: set[str],
) -> bool:
    if not job_phases or opp.failed or opp.blocked_reason:
        return False
    if opp.job_id is not None:
        if opp.job_id in failed_ids or kills_by_job.get(opp.job_id, 0) > 0:
            return False
    else:
        lowered = opp.job_name.lower()
        # Ambiguous job names without a job_id cannot prove which matrix/retry job succeeded or avoided OOM.
        if lowered in ambiguous or lowered in failed_unambiguous_names or kills_unambiguous_names.get(lowered, 0) > 0:
            return False
    if not meets_opportunity_threshold(opp.estimated_net_gain_pct):
        return False
    if opp.basis == SavingsBasis.EQUAL_TIME_PRICE:
        # Equal-time price scenarios require measured non-sparse coverage and peak telemetry with headroom.
        if any(
            (ratio := _coverage_ratio(phase)) is None or ratio < MIN_COMPLETE_COVERAGE_RATIO
            for phase in job_phases
        ):
            return False
        if not any(phase.peak_cores is not None for phase in job_phases):
            return False
        if any(
            phase.peak_cores is not None and phase.peak_cores >= phase.reserved_cores * NEAR_LIMIT_PEAK_RATIO
            for phase in job_phases
        ):
            return False
    return True


def _factual_finding(phase: PhaseCpuSummaryV1, *, suppressed_opportunity: bool = False) -> str:
    if phase.failed:
        return "Job failed (sizing withheld)"
    if phase.avg_cores is None and phase.peak_cores is None:
        return "CPU usage unknown"
    ratio = _coverage_ratio(phase)
    if ratio is not None and ratio < MIN_COMPLETE_COVERAGE_RATIO:
        return f"Sparse samples ({ratio:.0%} coverage)"
    if phase.avg_cores is None or phase.peak_cores is None:
        return "Partial CPU data"
    if phase.note and not suppressed_opportunity:
        return phase.note
    if phase.peak_cores > phase.reserved_cores:
        return "Burst above reservation"
    if phase.avg_cores >= phase.reserved_cores * HIGH_AVG_UTILIZATION_RATIO:
        return "Well-utilized"
    if phase.peak_cores >= phase.reserved_cores * NEAR_LIMIT_PEAK_RATIO:
        return "Peak near limit"
    if phase.avg_cores >= phase.reserved_cores * WELL_UTILIZED_AVG_RATIO:
        return "Well-utilized"
    return "Measured"


def _opportunity_finding(opp: SizingOpportunityV1) -> str:
    basis_label = {
        SavingsBasis.EQUAL_TIME_PRICE: "equal-time price scenario",
        SavingsBasis.MODELED: "est. after overhead",
        SavingsBasis.MEASURED: "measured",
    }[opp.basis]
    transition = (
        f"{opp.current_pool} → {opp.recommended_pool}"
        if opp.current_pool and opp.recommended_pool and opp.current_pool != opp.recommended_pool
        else ""
    )
    qualifier = f"{transition}, {basis_label}" if transition else basis_label
    if opp.supported_cost_saving_pct is not None and meets_opportunity_threshold(opp.supported_cost_saving_pct):
        return f"{format_up_to_pct(opp.supported_cost_saving_pct)} lower cost ({qualifier})"
    assert opp.estimated_net_gain_pct is not None
    return f"{format_up_to_pct(opp.estimated_net_gain_pct)} net gain ({qualifier})"


def _phase_finding(
    phase: PhaseCpuSummaryV1,
    opp: SizingOpportunityV1 | None,
    *,
    eligible: bool,
    is_failed: bool,
    memory_kills: int,
    has_other_low_phase: bool,
) -> str:
    if is_failed:
        return "Job failed (sizing withheld)"
    if memory_kills > 0:
        return f"{memory_kills} OOM {'kill' if memory_kills == 1 else 'kills'} (sizing withheld)"
    if phase.avg_cores is None and phase.peak_cores is None:
        return "CPU usage unknown"
    if opp is not None and eligible:
        # In multi-phase jobs (e.g. setup peaking near ceiling alongside a low-CPU phase),
        # keep the high-peak phase factual while attaching the opportunity to the low phase.
        if (
            has_other_low_phase
            and phase.peak_cores is not None
            and phase.peak_cores >= phase.reserved_cores * NEAR_LIMIT_PEAK_RATIO
        ):
            return phase.note or "Peak near limit"
        return _opportunity_finding(opp)
    return _factual_finding(phase, suppressed_opportunity=opp is not None and not eligible)


def _concise_measurement_for_job(phases: list[PhaseCpuSummaryV1]) -> str:
    """Summarize measured CPU for one job using only explicit subjects or literal phase labels."""
    measured = [item for item in phases if item.avg_cores is not None or item.peak_cores is not None]
    if not measured:
        return ""
    if len(measured) == 1:
        row = measured[0]
        reserved = _format_cores(row.reserved_cores)
        subject = row.subject or row.label
        if row.avg_cores is not None and row.peak_cores is not None:
            return f"{subject} averaged {row.avg_cores:.1f} of {reserved} CPUs · peaked at {row.peak_cores:.1f}"
        if row.avg_cores is not None:
            return f"{subject} averaged {row.avg_cores:.1f} of {reserved} CPUs"
        assert row.peak_cores is not None
        return f"{subject} peaked at {row.peak_cores:.1f} of {reserved} CPUs"
    with_avg = [item for item in measured if item.avg_cores is not None]
    primary = min(with_avg, key=lambda item: (item.avg_cores or 0.0, item.label)) if with_avg else measured[0]
    with_peak = [item for item in measured if item.peak_cores is not None]
    peak_phase = max(with_peak, key=lambda item: (item.peak_cores or 0.0, item.label)) if with_peak else None
    reserved = _format_cores(primary.reserved_cores)
    parts: list[str] = []
    if primary.avg_cores is not None:
        subject = primary.subject or primary.label
        parts.append(f"{subject} averaged {primary.avg_cores:.1f} of {reserved} CPUs")
    if peak_phase is not None and peak_phase.peak_cores is not None:
        if peak_phase is not primary and peak_phase.phase:
            parts.append(f"{peak_phase.phase} peaked at {peak_phase.peak_cores:.1f}")
        else:
            parts.append(f"peaked at {peak_phase.peak_cores:.1f}")
    return " · ".join(parts)


def _concise_title_metric(opp: SizingOpportunityV1, job_phases: list[PhaseCpuSummaryV1]) -> str:
    if opp.supported_cost_saving_pct is not None and meets_opportunity_threshold(opp.supported_cost_saving_pct):
        base = f"{format_up_to_pct(opp.supported_cost_saving_pct)} lower cost"
        return f"{base} (equal-time)" if opp.basis == SavingsBasis.EQUAL_TIME_PRICE else base
    with_avg = [item for item in job_phases if item.avg_cores is not None]
    if with_avg:
        low = min(with_avg, key=lambda item: (item.avg_cores or 0.0, item.label))
        assert low.avg_cores is not None
        return f"{low.avg_cores:.1f} / {_format_cores(low.reserved_cores)} avg CPUs"
    assert opp.estimated_net_gain_pct is not None
    return f"{format_up_to_pct(opp.estimated_net_gain_pct)} net gain"


def _collect_inputs(
    jobs: list[ObservedJobV1],
    report: CiObservabilityReportV1 | None,
    seam: RunnerSizingEvidenceV1 | None,
) -> _CollectedSizingInputs:
    allocated = [job for job in jobs if job.cpu_allocation is not None]
    latest_attempt = (
        report.provenance.run_attempt
        if report is not None
        else max((_effective_attempt(job) for job in allocated), default=1)
    )
    latest_jobs = [job for job in jobs if _effective_attempt(job) == latest_attempt]
    latest_allocated = [job for job in allocated if _effective_attempt(job) == latest_attempt]
    earlier_allocated = [job for job in allocated if _effective_attempt(job) != latest_attempt]

    latest_job_ids = {job.job_id for job in latest_jobs}
    providers = read_evidence(report) if report else []
    kills_by_job = {
        job_id: count for provider in providers for job_id, count in provider.memory_kills().items()
        if job_id in latest_job_ids and count > 0
    }

    phases: list[PhaseCpuSummaryV1] = []
    covered_ids: set[int] = set()
    covered_name_only: set[str] = set()
    seen_phase_keys: set[tuple[JobIdentity, str | None]] = set()
    if seam is not None:
        for item in seam.phases:
            if item.job_id is not None and item.job_id not in latest_job_ids:
                continue
            if item.run_attempt is not None and item.run_attempt != latest_attempt:
                continue
            key = (item.identity, item.phase.lower() if item.phase else None)
            if key in seen_phase_keys:
                continue
            seen_phase_keys.add(key)
            phases.append(item)
            if item.job_id is not None:
                covered_ids.add(item.job_id)
            else:
                covered_name_only.add(item.job_name.lower())

    ambiguous = _ambiguous_names(latest_jobs, phases)

    # Prevent double reporting without hiding distinct matrix/retry jobs that share a name.
    for job in latest_allocated:
        lowered = job.name.lower()
        if job.job_id in covered_ids or (lowered not in ambiguous and lowered in covered_name_only):
            continue
        alloc = job.cpu_allocation
        assert alloc is not None
        avg = (
            alloc.used_core_seconds / alloc.covered_seconds
            if alloc.covered_seconds > 0 and alloc.used_core_seconds is not None
            else None
        )
        phases.append(
            PhaseCpuSummaryV1(
                job_id=job.job_id,
                job_name=job.name,
                run_attempt=_effective_attempt(job),
                pool=alloc.pool,
                reserved_cores=alloc.cores,
                avg_cores=avg,
                peak_cores=alloc.peak_sampled_cores,
                covered_seconds=alloc.covered_seconds,
                occupied_seconds=alloc.occupied_seconds,
                failed=_job_failed(job),
            )
        )

    opportunities: list[SizingOpportunityV1] = []
    seen_opp_keys: set[JobIdentity] = set()
    if seam is not None:
        for opp in seam.opportunities:
            if opp.job_id is not None and opp.job_id not in latest_job_ids:
                continue
            if opp.run_attempt is not None and opp.run_attempt != latest_attempt:
                continue
            if opp.identity in seen_opp_keys:
                continue
            seen_opp_keys.add(opp.identity)
            opportunities.append(opp)

    return _CollectedSizingInputs(
        phases=phases,
        earlier_jobs=earlier_allocated,
        latest_jobs=latest_jobs,
        opportunities=opportunities,
        kills_by_job=kills_by_job,
        provider_jobs=evidence_jobs(providers),
        ambiguous=ambiguous,
    )


def _phases_for_opportunity(
    opp: SizingOpportunityV1,
    phases_by_identity: dict[JobIdentity, list[PhaseCpuSummaryV1]],
    ambiguous: set[str],
) -> list[PhaseCpuSummaryV1]:
    if opp.identity in phases_by_identity:
        return phases_by_identity[opp.identity]
    lowered = opp.job_name.lower()
    if lowered in ambiguous:
        return []
    if opp.job_id is None:
        matches = [
            group
            for (_, _), group in phases_by_identity.items()
            if group and group[0].job_name.lower() == lowered
        ]
        return matches[0] if len(matches) == 1 else []
    return phases_by_identity.get(("name", lowered), [])


def _summarize_headline(
    phases: list[PhaseCpuSummaryV1],
    phases_by_identity: dict[JobIdentity, list[PhaseCpuSummaryV1]],
    eligible_opps: list[SizingOpportunityV1],
    failed_phase_identities: set[JobIdentity],
    ambiguous: set[str],
    total_ooms: int,
    seam: RunnerSizingEvidenceV1 | None,
) -> tuple[str, str]:
    measured_phases = [item for item in phases if item.avg_cores is not None or item.peak_cores is not None]
    if eligible_opps:
        top = eligible_opps[0]
        top_phases = _phases_for_opportunity(top, phases_by_identity, ambiguous)
        subject = f"{top.job_name} (+{len(eligible_opps) - 1} more)" if len(eligible_opps) > 1 else top.job_name
        title = f"Runner sizing · 🟡 {subject} · {_concise_title_metric(top, top_phases)}"
        subtitle = (
            (seam.headline_detail if seam and seam.headline_detail else None)
            or top.summary_measurement
            or _concise_measurement_for_job(top_phases)
            or f"{top.job_name} sizing opportunity"
        )
        return title, subtitle
    if total_ooms > 0:
        return (
            "Runner sizing · 🔴 OOM observed",
            f"{total_ooms} OOM {'kill' if total_ooms == 1 else 'kills'} observed · downsizing withheld",
        )
    if not measured_phases:
        unique_jobs = len({phase.identity for phase in phases})
        pools = sorted({phase.pool for phase in phases if phase.pool})
        pool_text = f" ({', '.join(pools[:3])})" if pools else ""
        return (
            "Runner sizing · ⚪ No CPU telemetry",
            f"Reserved across {unique_jobs} {'job' if unique_jobs == 1 else 'jobs'}{pool_text} · CPU usage unknown",
        )
    if all(phase.identity in failed_phase_identities for phase in measured_phases):
        first = measured_phases[0]
        lead = _concise_measurement_for_job(phases_by_identity.get(first.identity, [first]))
        subtitle = f"{lead} · sizing withheld on failure" if lead else "Sizing withheld on failed run"
        return "Runner sizing · ⚪ Failed run", subtitle

    well_utilized = not failed_phase_identities and all(
        (coverage := _coverage_ratio(item)) is not None and coverage >= MIN_COMPLETE_COVERAGE_RATIO
        and item.avg_cores is not None
        and item.avg_cores >= item.reserved_cores * WELL_UTILIZED_AVG_RATIO
        for item in phases
    )
    title = "Runner sizing · 🟢 Well-utilized" if well_utilized else "Runner sizing · ⚪ Measured"
    if seam and seam.headline_detail:
        return title, seam.headline_detail
    lead = max(measured_phases, key=lambda item: (item.avg_cores or 0.0, item.peak_cores or 0.0, item.label))
    return title, _concise_measurement_for_job(phases_by_identity.get(lead.identity, [lead]))


def _render_diagnostics(
    phases: list[PhaseCpuSummaryV1],
    earlier_jobs: list[ObservedJobV1],
    *,
    used_equal_time: bool,
) -> list[str]:
    notes: list[str] = []
    pools_seen: dict[str, set[str]] = {}
    for phase in phases:
        if phase.pool:
            pools_seen.setdefault(phase.pool, set()).add(_format_cores(phase.reserved_cores))
    all_have_coverage = bool(phases) and all(
        phase.occupied_seconds is not None and phase.covered_seconds is not None for phase in phases
    )
    diag_parts: list[str] = []
    if pools_seen:
        formatted = [
            f"{markdown.code(pool)} ({'/'.join(sorted(cores))} CPUs)"
            for pool, cores in sorted(pools_seen.items())
        ]
        diag_parts.append("Pools: " + ", ".join(formatted))
    if all_have_coverage:
        occupied_total = sum(phase.occupied_seconds or 0.0 for phase in phases)
        covered_total = sum(
            min(phase.covered_seconds or 0.0, phase.occupied_seconds or 0.0) for phase in phases
        )
        if occupied_total > 0:
            diag_parts.append(f"{covered_total / occupied_total:.0%} CPU sample coverage")
    elif any(phase.covered_seconds is not None or phase.occupied_seconds is not None for phase in phases):
        diag_parts.append("CPU sample coverage partial")
    if diag_parts:
        notes.append(" · ".join(diag_parts) + ".")
    if used_equal_time:
        notes.append(
            "Equal-time price scenarios compare list rates at unchanged runtime; "
            "actual savings depend on runtime changes and memory headroom."
        )
    if earlier_jobs:
        earlier_items = []
        for job in earlier_jobs[:5]:
            alloc = job.cpu_allocation
            assert alloc is not None
            avg = (
                f"{alloc.used_core_seconds / alloc.covered_seconds:.1f} / {_format_cores(alloc.cores)}"
                if alloc.covered_seconds > 0 and alloc.used_core_seconds is not None
                else f"unknown / {_format_cores(alloc.cores)}"
            )
            earlier_items.append(f"{markdown.code(job.name)} (attempt {_effective_attempt(job)}, {avg} avg)")
        extra = f" (+{len(earlier_jobs) - 5} more)" if len(earlier_jobs) > 5 else ""
        notes.append("Earlier attempts excluded from sizing summary: " + ", ".join(earlier_items) + extra + ".")
    return ["", *notes] if notes else []


def _render_phase_rows(
    phases: list[PhaseCpuSummaryV1],
    phases_by_identity: dict[JobIdentity, list[PhaseCpuSummaryV1]],
    opp_by_id: dict[int, SizingOpportunityV1],
    opp_by_name_only: dict[str, SizingOpportunityV1],
    eligible_identities: set[JobIdentity],
    failed_phase_identities: set[JobIdentity],
    kills_by_job: dict[int, int],
    kills_unambiguous_names: dict[str, int],
    ambiguous: set[str],
) -> tuple[list[str], bool]:
    rows: list[str] = [
        "| Job phase | Avg / reserved | Peak | Finding |",
        "| --- | ---: | ---: | --- |",
    ]
    used_equal_time = False
    for phase in phases:
        opp = _match_opportunity(phase, opp_by_id, opp_by_name_only, ambiguous)
        is_eligible = opp is not None and opp.identity in eligible_identities
        is_failed = phase.identity in failed_phase_identities
        job_group = phases_by_identity.get(phase.identity, [phase])
        has_other_low_phase = any(
            sibling is not phase
            and (sibling.peak_cores is None or sibling.peak_cores < sibling.reserved_cores * NEAR_LIMIT_PEAK_RATIO)
            for sibling in job_group
        )
        kills = _phase_memory_kills(phase, kills_by_job, kills_unambiguous_names, ambiguous)
        finding = _phase_finding(
            phase,
            opp,
            eligible=is_eligible,
            is_failed=is_failed,
            memory_kills=kills,
            has_other_low_phase=has_other_low_phase,
        )
        if is_eligible and opp is not None and opp.basis == SavingsBasis.EQUAL_TIME_PRICE:
            used_equal_time = True
        rows.append(
            f"| {markdown.plain_cell(phase.label)} | {_format_cpu_ratio(phase.avg_cores, phase.reserved_cores)} | "
            f"{_format_peak(phase.peak_cores)} | {markdown.plain_cell(finding)} |"
        )
    return rows, used_equal_time


@dataclass(frozen=True)
class _EvaluatedSizing:
    collected: _CollectedSizingInputs
    phases_by_identity: dict[JobIdentity, list[PhaseCpuSummaryV1]]
    failed_phase_identities: set[JobIdentity]
    kills_unambiguous_names: dict[str, int]
    opp_by_id: dict[int, SizingOpportunityV1]
    opp_by_name_only: dict[str, SizingOpportunityV1]
    eligible_opps: list[SizingOpportunityV1]
    eligible_identities: set[JobIdentity]


def _evaluate_sizing(
    jobs: list[ObservedJobV1],
    report: CiObservabilityReportV1 | None,
    seam: RunnerSizingEvidenceV1 | None,
) -> _EvaluatedSizing:
    collected = _collect_inputs(jobs, report, seam)
    ambiguous = collected.ambiguous
    failed_ids = {job.job_id for job in collected.latest_jobs if _job_failed(job)} | {
        phase.job_id for phase in collected.phases if phase.failed and phase.job_id is not None
    }
    failed_unambiguous_names = {
        job.name.lower() for job in collected.latest_jobs if _job_failed(job) and job.name.lower() not in ambiguous
    } | {
        phase.job_name.lower() for phase in collected.phases if phase.failed and phase.job_name.lower() not in ambiguous
    }
    kills_unambiguous_names: dict[str, int] = {}
    for job in collected.latest_jobs:
        lowered = job.name.lower()
        if job.job_id in collected.kills_by_job and lowered not in ambiguous:
            kills_unambiguous_names[lowered] = max(
                kills_unambiguous_names.get(lowered, 0), collected.kills_by_job[job.job_id]
            )

    phases_by_identity: dict[JobIdentity, list[PhaseCpuSummaryV1]] = {}
    failed_phase_identities: set[JobIdentity] = set()
    for phase in collected.phases:
        phases_by_identity.setdefault(phase.identity, []).append(phase)
        if _phase_failed(phase, failed_ids, failed_unambiguous_names, ambiguous):
            failed_phase_identities.add(phase.identity)

    opp_by_id: dict[int, SizingOpportunityV1] = {}
    opp_by_name_only: dict[str, SizingOpportunityV1] = {}
    eligible_opps: list[SizingOpportunityV1] = []
    eligible_identities: set[JobIdentity] = set()
    for opp in collected.opportunities:
        if opp.job_id is not None:
            opp_by_id[opp.job_id] = opp
        else:
            opp_by_name_only[opp.job_name.lower()] = opp
        opp_phases = _phases_for_opportunity(opp, phases_by_identity, ambiguous)
        if _is_eligible_opportunity(
            opp,
            opp_phases,
            failed_ids,
            failed_unambiguous_names,
            collected.kills_by_job,
            kills_unambiguous_names,
            ambiguous,
        ):
            eligible_opps.append(opp)
            eligible_identities.add(opp.identity)

    eligible_opps.sort(
        key=lambda item: (
            item.supported_cost_saving_pct if item.supported_cost_saving_pct is not None else Decimal(-1),
            item.estimated_net_gain_pct if item.estimated_net_gain_pct is not None else Decimal(-1),
            item.job_name,
        ),
        reverse=True,
    )
    return _EvaluatedSizing(
        collected=collected,
        phases_by_identity=phases_by_identity,
        failed_phase_identities=failed_phase_identities,
        kills_unambiguous_names=kills_unambiguous_names,
        opp_by_id=opp_by_id,
        opp_by_name_only=opp_by_name_only,
        eligible_opps=eligible_opps,
        eligible_identities=eligible_identities,
    )


def render_runner_sizing(
    jobs: list[ObservedJobV1],
    *,
    report: CiObservabilityReportV1 | None = None,
    sizing: RunnerSizingEvidenceV1 | None = None,
) -> list[str]:
    """Render the closed ``Runner sizing`` details section when CPU evidence exists."""
    seam = sizing if sizing is not None else (read_runner_sizing_evidence(report) if report is not None else None)
    state = _evaluate_sizing(jobs, report, seam)
    collected = state.collected
    if not collected.phases and not collected.earlier_jobs:
        return []

    title, subtitle = _summarize_headline(
        collected.phases,
        state.phases_by_identity,
        state.eligible_opps,
        state.failed_phase_identities,
        collected.ambiguous,
        sum(collected.kills_by_job.values()),
        seam,
    )
    # Select detail rows only after sizing. Two highlighted steps must never
    # replace a job's full duration in coverage or savings calculations.
    jobs_by_id = {job.job_id: job for job in collected.latest_jobs}
    workloads = workload_jobs(report) if report is not None and collected.provider_jobs else {}
    display_rows = []
    for phase in collected.phases:
        job_id = phase.job_id
        if (
            phase.phase is None and job_id is not None and job_id in jobs_by_id and job_id in collected.provider_jobs
            and phase.identity not in state.failed_phase_identities and job_id not in collected.kills_by_job
            and not _match_opportunity(phase, state.opp_by_id, state.opp_by_name_only, collected.ambiguous)
        ):
            native = _native_rows(jobs_by_id[job_id], collected.provider_jobs[job_id], workloads.get(job_id))
            if native:
                display_rows.extend(native)
                continue
        display_rows.append(phase)
    details, used_equal_time = _render_phase_rows(
        display_rows,
        state.phases_by_identity,
        state.opp_by_id,
        state.opp_by_name_only,
        state.eligible_identities,
        state.failed_phase_identities,
        collected.kills_by_job,
        state.kills_unambiguous_names,
        collected.ambiguous,
    )
    details += _render_diagnostics(collected.phases, collected.earlier_jobs, used_equal_time=used_equal_time)
    return [markdown.report_section(title, [subtitle], details)]


def render_cpu_diagnostics(
    report: CiObservabilityReportV1,
    *,
    assets_base_url: str | None = None,
    sizing: RunnerSizingEvidenceV1 | None = None,
) -> list[str]:
    """Render visual CPU utilization bars for the Runners fold without custom sizing grades.

    Drops the Peak column when no job has peak telemetry, omits unmeasured jobs from the table
    and explains missing readings once below with explicit coverage denominators.
    """
    seam = sizing if sizing is not None else read_runner_sizing_evidence(report)
    state = _evaluate_sizing(report.billing_jobs, report, seam)
    collected = state.collected
    if not collected.phases and not collected.earlier_jobs:
        return []

    measured = [p for p in collected.phases if p.avg_cores is not None or p.peak_cores is not None]
    unmeasured = [p for p in collected.phases if p.avg_cores is None and p.peak_cores is None]
    if not measured:
        pools = sorted({p.pool for p in collected.phases if p.pool})
        pool_text = " (" + ", ".join(markdown.html_code(pool) for pool in pools[:4]) + ")" if pools else ""
        return [
            f"<sub><strong>Runner CPU:</strong> No CPU samples recorded across {len(collected.phases)} "
            f"{'job' if len(collected.phases) == 1 else 'jobs'}{pool_text}. "
            "Add <code>measure-runner-cpu</code> or Jog telemetry to measure utilization.</sub>"
        ]

    has_peak = any(p.peak_cores is not None for p in measured)
    lines: list[str] = ["**Runner CPU utilization**", ""]
    if has_peak:
        lines += ["| Job (pool) | Avg CPU utilization | Peak |", "| :--- | :--- | ---: |"]
    else:
        lines += ["| Job (pool) | Avg CPU utilization |", "| :--- | :--- |"]

    used_equal_time = False
    ordered = sorted(
        measured,
        key=lambda p: (p.reserved_cores, p.occupied_seconds or 0.0, p.label),
        reverse=True,
    )
    for phase in ordered:
        opp = _match_opportunity(phase, state.opp_by_id, state.opp_by_name_only, collected.ambiguous)
        is_eligible = opp is not None and opp.identity in state.eligible_identities
        is_failed = phase.identity in state.failed_phase_identities
        kills = _phase_memory_kills(phase, collected.kills_by_job, state.kills_unambiguous_names, collected.ambiguous)
        ratio = _coverage_ratio(phase)
        job_group = state.phases_by_identity.get(phase.identity, [phase])
        has_other_low_phase = any(
            sibling is not phase
            and (sibling.peak_cores is None or sibling.peak_cores < sibling.reserved_cores * NEAR_LIMIT_PEAK_RATIO)
            for sibling in job_group
        )

        # Put row-specific exceptions beside the job name; never repeat missing-peak boilerplate.
        inline_tags: list[str] = []
        sub_parts: list[str] = []
        if phase.pool:
            sub_parts.append(markdown.html_code(phase.pool))
        if is_failed:
            bar_kind = "fail"
            inline_tags.append("failed")
        elif kills > 0:
            bar_kind = "fail"
            inline_tags.append(f"{kills} OOM {'kill' if kills == 1 else 'kills'}")
        elif is_eligible and opp is not None:
            if opp.basis == SavingsBasis.EQUAL_TIME_PRICE:
                used_equal_time = True
            bar_kind = "warn"
            sub_parts.append(
                markdown.plain_cell(
                    _phase_finding(
                        phase,
                        opp,
                        eligible=True,
                        is_failed=False,
                        memory_kills=0,
                        has_other_low_phase=has_other_low_phase,
                    )
                )
            )
        elif ratio is not None and ratio < MIN_COMPLETE_COVERAGE_RATIO:
            bar_kind = "warn"
        elif phase.peak_cores is not None and phase.peak_cores >= phase.reserved_cores * NEAR_LIMIT_PEAK_RATIO:
            bar_kind = "warn"
            inline_tags.append("near CPU limit")
        else:
            bar_kind = "run"

        if ratio is not None:
            if ratio < MIN_COMPLETE_COVERAGE_RATIO:
                sub_parts.append(f"sampled {ratio:.0%} of the time")
            else:
                sub_parts.append(f"{ratio:.0%} sampled")

        label_name = short_job_name(phase.job_name)
        if phase.phase:
            label_name = f"{label_name} · {phase.phase}"
        tag_suffix = " · " + " · ".join(inline_tags) if inline_tags else ""
        sub_line = f"<br><sub>{' · '.join(sub_parts)}</sub>" if sub_parts else ""
        job_cell = f"**{markdown.plain_cell(label_name)}**{tag_suffix}{sub_line}"

        reserved_text = _format_cores(phase.reserved_cores)
        if phase.avg_cores is not None:
            alt = f"{phase.avg_cores:.1f} of {reserved_text} CPUs ({util:.0%})" if (util := phase.avg_cores / phase.reserved_cores) >= 0 else ""
            bar = percent_bar(
                [(bar_kind, min(util, 1.0)), ("track", max(0.0, 1.0 - min(util, 1.0)))],
                assets_base_url=assets_base_url,
                alt=alt,
            )
            util_cell = f"{bar}<br><sub>**{phase.avg_cores:.1f} / {reserved_text} CPUs** ({util:.0%})</sub>"
        else:
            util_cell = f"avg unmeasured / {reserved_text} CPUs"

        if has_peak:
            pk = f"{phase.peak_cores:.1f}" if phase.peak_cores is not None else "—"
            lines.append(f"| {job_cell} | {util_cell} | {pk} |")
        else:
            lines.append(f"| {job_cell} | {util_cell} |")

    # Explain every missing reading ONCE with explicit coverage denominator.
    notes: list[str] = []
    if not has_peak:
        notes.append(
            "Peak CPU omitted: <code>measure-runner-cpu</code> records job averages only "
            "(periodic sampling or Jog telemetry is needed for peaks)."
        )
    if unmeasured:
        names = ", ".join(
            f"{markdown.html_code(short_job_name(p.job_name))}"
            + (f" ({format_seconds(p.occupied_seconds)})" if p.occupied_seconds is not None else "")
            for p in unmeasured[:5]
        )
        extra = f" (+{len(unmeasured) - 5} more)" if len(unmeasured) > 5 else ""
        notes.append(
            f"{len(unmeasured)} {'job' if len(unmeasured) == 1 else 'jobs'} had no CPU probe: {names}{extra}."
        )
    all_have_occ = all(p.occupied_seconds is not None and p.covered_seconds is not None for p in collected.phases)
    if all_have_occ:
        occ_total = sum(p.occupied_seconds or 0.0 for p in collected.phases)
        cov_total = sum(min(p.covered_seconds or 0.0, p.occupied_seconds or 0.0) for p in collected.phases)
        if occ_total > 0:
            notes.append(
                f"Sample coverage: {cov_total / occ_total:.0%} "
                f"({format_seconds(cov_total)} of {format_seconds(occ_total)} occupied across {len(collected.phases)} jobs)."
            )
    if used_equal_time:
        notes.append(
            "Equal-time price scenarios compare list rates at unchanged runtime; "
            "actual savings depend on runtime changes and memory headroom."
        )
    if notes:
        lines += ["", "<sub>" + " ".join(notes) + "</sub>"]
    return lines
