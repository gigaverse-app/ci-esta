"""Runner sizing presentation, P=10% net-gain gating, and typed integration seam.

Concurrent telemetry, phase-extraction, and sizing engines supply structured evidence
via ``report.extensions["ci-esta.runner-sizing"]`` (``RunnerSizingEvidenceV1``).
This module owns sticky presentation ONLY: it stays independent of runner-provider
catalogs and pricing engines, enforces the P=10% unrounded net-gain gate and
failure/OOM guards, and draws plain ``cpu_allocation`` measurements when there is no advice.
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
from ci_esta.ci_observability.providers import read_evidence

if TYPE_CHECKING:
    from ci_esta.ci_observability.models import CiObservabilityReportV1, ObservedJobV1

RUNNER_SIZING_EXTENSION = "ci-esta.runner-sizing"

#: Inclusive minimum estimated NET gain (%) for an affected job after overhead.
#: INVARIANT: No optimization opportunity is surfaced anywhere (summary or expanded
#: details) below this unrounded threshold. Enforced in ``meets_opportunity_threshold``.
MIN_OPPORTUNITY_NET_GAIN_PCT = Decimal("10")

#: Minimum fraction of occupied duration covered by CPU samples for non-sparse findings.
MIN_COMPLETE_COVERAGE_RATIO = 0.5

#: Peak-to-reserved ratio at or above which a phase/job is near its CPU ceiling.
NEAR_LIMIT_PEAK_RATIO = 0.85

JobIdentity = tuple[Literal["id"], int] | tuple[Literal["name"], str]


@dataclass(frozen=True)
class _CollectedSizingInputs:
    phases: list[PhaseCpuSummaryV1]
    latest_jobs: list[ObservedJobV1]
    opportunities: list[SizingOpportunityV1]
    kills_by_job: dict[int, int]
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


def _near_limit(phase: PhaseCpuSummaryV1) -> bool:
    return phase.peak_cores is not None and phase.peak_cores >= phase.reserved_cores * NEAR_LIMIT_PEAK_RATIO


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
        latest_jobs=latest_jobs,
        opportunities=opportunities,
        kills_by_job=kills_by_job,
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
    if not collected.phases:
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
        near_limit = _near_limit(phase)
        # Advice about a job goes to its quiet phase, never to the setup that filled the machine.
        advised = is_eligible and not (
            near_limit and any(not _near_limit(other) for other in state.phases_by_identity[phase.identity]))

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
        elif advised and opp is not None:
            if opp.basis == SavingsBasis.EQUAL_TIME_PRICE:
                used_equal_time = True
            bar_kind = "warn"
            sub_parts.append(markdown.plain_cell(_opportunity_finding(opp)))
        elif ratio is not None and ratio < MIN_COMPLETE_COVERAGE_RATIO:
            bar_kind = "warn"
        elif near_limit:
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
                f"({format_seconds(cov_total)} of {format_seconds(occ_total)} occupied across {len(collected.phases)} "
                f"{'job' if len(collected.phases) == 1 else 'jobs'})."
            )
    if used_equal_time:
        notes.append(
            "Equal-time price scenarios compare list rates at unchanged runtime; "
            "actual savings depend on runtime changes and memory headroom."
        )
    if notes:
        lines += ["", "<sub>" + " ".join(notes) + "</sub>"]
    return lines
