"""Provider-neutral per-phase CPU, duration, overlap and evidence attribution.

This module owns shared lifecycle-phase accounting, interval overlap math, and
evidence-backed diagnostic attribution derived from ``CiObservabilityReportV1``.
Presentation (sticky comments/Markdown) and workload-specific helpers stay separate.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import timedelta
from enum import StrEnum
from itertools import pairwise
from statistics import median
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

from ci_esta.ci_observability.critical_path import PathNode, hydrate_observed_nodes
from ci_esta.measurements import CacheOperationMeasurement, ShardPoolMeasurement
from ci_esta.timing import TimingStatus

if TYPE_CHECKING:
    from ci_esta.ci_observability.models import (
        CiObservabilityReportV1,
        ObservedJobV1,
        ObservedStepV1,
        RunnerCpuAllocation,
        StepCpuAllocation,
    )

# Conservative thresholds centralized so attribution is deterministic and never overclaims.
UPSTREAM_WAIT_MIN_SECONDS = 10.0
UPSTREAM_WAIT_MIN_SHARE = 0.25
UPSTREAM_WAIT_MIN_JOB_WALL_SECONDS = 10.0
HANDOFF_DELAY_MIN_SECONDS = 5.0
RUNNER_QUEUE_MIN_SECONDS = 10.0
NON_WORK_OVERHEAD_MIN_SECONDS = 15.0
NON_WORK_OVERHEAD_MIN_SHARE = 0.40
UNACCOUNTED_GAP_MIN_SECONDS = 5.0
UNACCOUNTED_GAP_MIN_SHARE = 0.15
PEAK_OUTSIDE_WORK_MIN_RATIO = 1.5
PEAK_OUTSIDE_WORK_MIN_DELTA_CORES = 1.5
UNDERUTILIZED_CPU_MAX_RATIO = 0.55
UNDERUTILIZED_CPU_MIN_COVERED_SECONDS = 10.0
UNDERUTILIZED_CPU_MIN_ALLOCATED_CORES = 2.0
OCCUPANCY_DIVERGENCE_MIN_OCCUPANCY = 0.80
OCCUPANCY_DIVERGENCE_MAX_CPU_UTILIZATION = 0.55
SHARD_IMBALANCE_MAX_OCCUPANCY = 0.70
SHARD_IMBALANCE_MIN_TAIL_TO_MEDIAN = 1.5
SHARD_IMBALANCE_MIN_WALL_SECONDS = 10.0
COMPLETE_COVERAGE_RATIO = 0.95
COMPLETE_COVERAGE_TOLERANCE_SECONDS = 2.0


class CpuScope(StrEnum):
    JOB = "job"
    STEP = "step"
    UNKNOWN = "unknown"


class CpuSource(StrEnum):
    PROVIDER_TELEMETRY = "provider_telemetry"
    JOB_COUNTER = "job_counter"
    RESOURCE_LOG = "resource_log"
    PROMETHEUS = "prometheus"
    MIXED = "mixed"
    UNKNOWN = "unknown"


class StepPhase(StrEnum):
    """Lifecycle phase of a step, kept separate from workload and operation semantics."""

    SETUP = "setup"
    WORK = "work"
    WAIT = "wait"
    TEARDOWN = "teardown"
    MIXED = "mixed"
    UNKNOWN = "unknown"


PHASE_ORDER: tuple[StepPhase, ...] = (
    StepPhase.SETUP,
    StepPhase.WORK,
    StepPhase.WAIT,
    StepPhase.TEARDOWN,
    StepPhase.MIXED,
    StepPhase.UNKNOWN,
)


class ClassificationBasis(StrEnum):
    EXACT_LIFECYCLE = "exact_lifecycle"
    STRUCTURED_EVIDENCE = "structured_evidence"
    KNOWN_ACTION = "known_action"
    EXPLICIT_OVERRIDE = "explicit_override"
    NAME_HINT = "name_hint"
    UNCLASSIFIED = "unclassified"


class EvidenceConfidence(StrEnum):
    AUTHORITATIVE = "authoritative"
    LOW = "low"
    UNKNOWN = "unknown"


class EvidenceStatus(StrEnum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"


class ShardPoolMatchStatus(StrEnum):
    MATCHED = "matched"
    UNMATCHED = "unmatched"
    AMBIGUOUS = "ambiguous"


class BottleneckKind(StrEnum):
    UPSTREAM_HANDOFF_WAIT = "upstream_handoff_wait"
    PREREQUISITE_HANDOFF_DELAY = "prerequisite_handoff_delay"
    WORKFLOW_SCHEDULING_DELAY = "workflow_scheduling_delay"
    RUNNER_QUEUE_WAIT = "runner_queue_wait"
    NON_WORK_PHASE_OVERHEAD = "non_work_phase_overhead"
    PEAK_CPU_OUTSIDE_STEP = "peak_cpu_outside_step"
    UNDERUTILIZED_MEASURED_CPU = "underutilized_measured_cpu"
    OCCUPANCY_CPU_DIVERGENCE = "occupancy_cpu_divergence"
    SHARD_IMBALANCE = "shard_imbalance"
    UNACCOUNTED_JOB_TIME = "unaccounted_job_time"


class StepDiagnosticsV1(BaseModel):
    """Per-step lifecycle classification with basis/confidence, wall interval, and measured CPU."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    number: int = Field(ge=1)
    name: str
    phase: StepPhase
    classification_basis: ClassificationBasis
    classification_confidence: EvidenceConfidence
    status: str
    conclusion: str | None = None
    timing_status: TimingStatus
    wall_seconds: float | None = Field(default=None, ge=0)
    start_offset_seconds: float | None = None
    end_offset_seconds: float | None = None
    cpu_covered_seconds: float = Field(default=0.0, ge=0)
    used_core_seconds: float | None = Field(default=None, ge=0)
    average_cores: float | None = Field(default=None, ge=0)
    utilization_ratio: float | None = Field(default=None, ge=0)
    peak_sampled_cores: float | None = Field(default=None, ge=0)
    cpu_source: CpuSource | None = None


class PhaseDiagnosticsV1(BaseModel):
    """Per-phase duration, overlap, confidence split, and measured CPU inside one job."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    phase: StepPhase
    step_count: int = Field(ge=0)
    timed_step_count: int = Field(ge=0)
    untimed_step_count: int = Field(ge=0)
    skipped_step_count: int = Field(ge=0)
    summed_step_seconds: float | None = Field(default=None, ge=0)
    wall_seconds: float | None = Field(default=None, ge=0)
    authoritative_wall_seconds: float | None = Field(default=None, ge=0)
    hinted_wall_seconds: float | None = Field(default=None, ge=0)
    overlap_seconds: float | None = Field(default=None, ge=0)
    share_of_job_wall: float | None = Field(default=None, ge=0)
    cpu_status: EvidenceStatus = EvidenceStatus.UNAVAILABLE
    cpu_covered_seconds: float = Field(default=0.0, ge=0)
    cpu_coverage_ratio: float | None = Field(default=None, ge=0)
    used_core_seconds: float | None = Field(default=None, ge=0)
    unused_core_seconds: float | None = None
    average_cores: float | None = Field(default=None, ge=0)
    utilization_ratio: float | None = Field(default=None, ge=0)
    peak_sampled_cores: float | None = Field(default=None, ge=0)
    peak_step_number: int | None = Field(default=None, ge=1)
    peak_step_name: str | None = None


class JobCpuDiagnosticsV1(BaseModel):
    """Whole-job CPU accounting with explicit coverage and peak scopes."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    status: EvidenceStatus = EvidenceStatus.UNAVAILABLE
    pool: str | None = None
    allocated_cores: float | None = Field(default=None, gt=0)
    occupied_seconds: float | None = Field(default=None, gt=0)
    allocated_core_seconds: float | None = Field(default=None, gt=0)
    covered_seconds: float = Field(default=0.0, ge=0)
    coverage_ratio: float | None = Field(default=None, ge=0)
    coverage_scope: CpuScope | None = None
    source: CpuSource | None = None
    used_core_seconds: float | None = Field(default=None, ge=0)
    unused_core_seconds: float | None = None
    average_cores: float | None = Field(default=None, ge=0)
    utilization_ratio: float | None = Field(default=None, ge=0)
    peak_sampled_cores: float | None = Field(default=None, ge=0)
    peak_utilization_ratio: float | None = Field(default=None, ge=0)
    peak_scope: CpuScope | None = None
    peak_phase: StepPhase | None = None
    peak_phase_confidence: EvidenceConfidence | None = None
    peak_step_number: int | None = Field(default=None, ge=1)
    peak_step_name: str | None = None
    peak_source: CpuSource | None = None
    step_cpu_status: EvidenceStatus = EvidenceStatus.UNAVAILABLE
    step_cpu_covered_seconds: float = Field(default=0.0, ge=0)


class ShardPoolDiagnosticsV1(BaseModel):
    """Shard-slot occupancy and overlap, strictly separated from CPU utilization."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    pool: str
    configured_shards: int = Field(ge=1)
    measured_shards: int = Field(ge=1)
    complete_configured_shards: bool
    visible_cpu_count: int | None = Field(default=None, ge=1)
    wall_seconds: float = Field(ge=0)
    active_shard_seconds: float = Field(ge=0)
    overlap_seconds: float = Field(ge=0)
    capacity_slot_seconds: float = Field(ge=0)
    idle_slot_seconds: float = Field(ge=0)
    slot_occupancy: float | None = Field(default=None, ge=0)
    effective_active_slots: float | None = Field(default=None, ge=0)
    tail_to_median_ratio: float | None = Field(default=None, ge=0)
    match_status: ShardPoolMatchStatus
    matched_job_id: int | None = None
    matched_job_name: str | None = None
    slots_per_allocated_core: float | None = Field(default=None, ge=0)


class JobCriticalPathDiagnosticsV1(BaseModel):
    """Observed vs execution-only critical-path membership, waits, and slack for one job."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    status: EvidenceStatus = EvidenceStatus.UNAVAILABLE
    in_gate_ancestry: bool | None = None
    on_observed_critical_path: bool | None = None
    on_execution_critical_path: bool | None = None
    observed_slack_seconds: float | None = Field(default=None, ge=0)
    execution_slack_seconds: float | None = Field(default=None, ge=0)
    blocking_prerequisite: str | None = None
    upstream_wait_seconds: float | None = Field(default=None, ge=0)
    post_prerequisite_delay_seconds: float | None = Field(default=None, ge=0)
    handoff_delay_seconds: float | None = Field(default=None, ge=0)
    queue_seconds: float | None = Field(default=None, ge=0)
    downstream_blocked_jobs: list[str] = Field(default_factory=list)


class JobDiagnosticsV1(BaseModel):
    """Structured per-job phase, CPU, overlap, shard-occupancy, and critical-path evidence."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    job_id: int
    name: str
    run_attempt: int = Field(ge=1)
    status: str
    conclusion: str | None = None
    timing_status: TimingStatus
    wall_seconds: float | None = Field(default=None, ge=0)
    start_offset_seconds: float | None = None
    end_offset_seconds: float | None = None
    queued_offset_seconds: float | None = None
    queue_seconds: float | None = Field(default=None, ge=0)
    step_timing_status: EvidenceStatus
    summed_step_seconds: float | None = Field(default=None, ge=0)
    covered_step_wall_seconds: float | None = Field(default=None, ge=0)
    step_overlap_seconds: float | None = Field(default=None, ge=0)
    unaccounted_gap_seconds: float | None = Field(default=None, ge=0)
    pre_first_step_gap_seconds: float | None = Field(default=None, ge=0)
    inter_step_gap_seconds: float | None = Field(default=None, ge=0)
    post_last_step_gap_seconds: float | None = Field(default=None, ge=0)
    authoritative_non_work_seconds: float | None = Field(default=None, ge=0)
    overlap_with_other_jobs_seconds: float | None = Field(default=None, ge=0)
    phases: list[PhaseDiagnosticsV1] = Field(default_factory=list)
    steps: list[StepDiagnosticsV1] = Field(default_factory=list)
    cpu: JobCpuDiagnosticsV1 = Field(default_factory=JobCpuDiagnosticsV1)
    critical_path: JobCriticalPathDiagnosticsV1 = Field(default_factory=JobCriticalPathDiagnosticsV1)
    shard_pools: list[ShardPoolDiagnosticsV1] = Field(default_factory=list)
    missing_evidence: list[str] = Field(default_factory=list)


class BottleneckFindingV1(BaseModel):
    """One factual, evidence-authorized diagnostic (never authorized by name hints alone)."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    kind: BottleneckKind
    scope: Literal["run", "job", "phase", "step", "shard_pool"]
    job_id: int | None = None
    job_name: str | None = None
    phase: StepPhase | None = None
    step_number: int | None = Field(default=None, ge=1)
    step_name: str | None = None
    pool: str | None = None
    on_observed_critical_path: bool | None = None
    observed_slack_seconds: float | None = Field(default=None, ge=0)
    impact_seconds: float | None = Field(default=None, ge=0)
    ratio: float | None = Field(default=None, ge=0)
    summary: str


class RunDiagnosticsV1(BaseModel):
    """Provider-neutral run-level timing, overlap, per-phase CPU, and bottleneck attribution."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    schema_version: Literal["ci-esta/diagnostics/v1"] = "ci-esta/diagnostics/v1"
    evidence_status: EvidenceStatus
    critical_path_status: EvidenceStatus
    critical_path_reason: str = ""
    observed_elapsed_seconds: float | None = Field(default=None, ge=0)
    execution_critical_path_seconds: float | None = Field(default=None, ge=0)
    critical_path_delay_seconds: float | None = Field(default=None, ge=0)
    observed_critical_path: list[str] = Field(default_factory=list)
    execution_critical_path: list[str] = Field(default_factory=list)
    timed_job_count: int = Field(ge=0)
    skipped_job_count: int = Field(ge=0)
    untimed_job_count: int = Field(ge=0)
    prior_attempt_job_count: int = Field(default=0, ge=0)
    linked_worker_job_count: int = Field(default=0, ge=0)
    summed_job_wall_seconds: float | None = Field(default=None, ge=0)
    active_union_wall_seconds: float | None = Field(default=None, ge=0)
    span_wall_seconds: float | None = Field(default=None, ge=0)
    job_overlap_seconds: float | None = Field(default=None, ge=0)
    effective_concurrency: float | None = Field(default=None, ge=0)
    jobs: list[JobDiagnosticsV1] = Field(default_factory=list)
    shard_pools: list[ShardPoolDiagnosticsV1] = Field(default_factory=list)
    findings: list[BottleneckFindingV1] = Field(default_factory=list)
    missing_evidence: list[str] = Field(default_factory=list)


class _StepGapAccounting(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    step_timing_status: EvidenceStatus
    summed_step_seconds: float | None = None
    covered_step_wall_seconds: float | None = None
    step_overlap_seconds: float | None = None
    unaccounted_gap_seconds: float | None = None
    pre_first_step_gap_seconds: float | None = None
    inter_step_gap_seconds: float | None = None
    post_last_step_gap_seconds: float | None = None


class _RunOverlapSummary(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    summed_job_wall_seconds: float | None = None
    active_union_wall_seconds: float | None = None
    span_wall_seconds: float | None = None
    job_overlap_seconds: float | None = None
    effective_concurrency: float | None = None


# GitHub's default step name for `uses:` steps without an explicit `name:` is `Run <action-ref>`.
_KNOWN_SETUP_ACTIONS = (
    "actions/checkout",
    "actions/download-artifact",
    "actions/cache",
    "actions/cache/restore",
    "usejog/cache/restore",
    "astral-sh/setup-uv",
    "oven-sh/setup-bun",
    "docker/setup-buildx-action",
    "docker/login-action",
    "aws-actions/configure-aws-credentials",
)
_KNOWN_SETUP_ACTION_SUFFIXES = (
    "/actions/setup-cached-uv",
    "/actions/setup-cached-bun",
    "/actions/setup-python-uv",
    "/actions/measure-runner-cpu",
    "/actions/native-windows-git",
    "/actions/postgres-client",
    "/actions/service-container",
    "/actions/restore-lean-packages",
    "/actions/restore-test-timings",
)
_KNOWN_TEARDOWN_ACTIONS = (
    "actions/upload-artifact",
    "actions/cache/save",
    "usejog/cache/save",
)
_KNOWN_TEARDOWN_ACTION_SUFFIXES = (
    "/actions/learn-test-timings",
    "/actions/publish-shard-measurements",
    "/actions/promote-merged-pr-timings",
    "/actions/publish-prometheus-snapshot",
    "/actions/report-cache",
    "/actions/report-bun-tests",
)

# Low-confidence name hints ONLY. Wait is NEVER inferred from a step name alone.
_SETUP_HINT = re.compile(
    r"(?:^(?:run\s+)?check\s*out\b|\bgit\s+checkout\b|\bsetup\b|\bset\s+up\b"
    r"|\binstall\s+(?:dependenc(?:y|ies)|packages?|requirements?)\b"
    r"|\buv\s+(?:sync|pip\s+install|python\s+install)\b|\b(?:pip|npm|bun|pnpm|yarn|poetry)\s+(?:ci|install)\b"
    r"|\brestore\b.*\bcache\b)",
    re.IGNORECASE,
)
_WORK_HINT = re.compile(
    r"(?:\b(?:pytest|unittest|jest|vitest|playwright|cypress|ruff|eslint|flake8|actionlint"
    r"|mypy|(?:based)?pyright|pyrefly|tsc|typecheck|type-check|semgrep|trivy|twine)\b"
    r"|\b(?:run|execute)\s+(?:\w+\s+)?tests?\b|\btest\s+suite\b|\btests?\b)",
    re.IGNORECASE,
)
_TEARDOWN_HINT = re.compile(
    r"(?:\bupload\b.*\b(?:artifact|artifacts|log|logs|coverage|report|junit)\b"
    r"|\bsave\b.*\bcache\b|\bcleanup\b|\bclean\s+up\b|\bteardown\b|\btear\s+down\b)",
    re.IGNORECASE,
)
_AMBIGUOUS_ORCHESTRATION_PREFIX = re.compile(r"^\s*plan(?:ning)?\b", re.IGNORECASE)


def _known_action_phase(step_name: str) -> StepPhase | None:
    if step_name == "Measure runner CPU":
        return StepPhase.SETUP
    if not step_name.startswith("Run "):
        return None
    action_ref = step_name[4:].strip().partition("@")[0].strip()
    if " " in action_ref:
        return None
    if action_ref in _KNOWN_SETUP_ACTIONS or action_ref.startswith("actions/setup-") or action_ref.endswith(_KNOWN_SETUP_ACTION_SUFFIXES):
        return StepPhase.SETUP
    if action_ref in _KNOWN_TEARDOWN_ACTIONS or action_ref.endswith(_KNOWN_TEARDOWN_ACTION_SUFFIXES):
        return StepPhase.TEARDOWN
    return None


def classify_step_phase(
    name: str,
    *,
    prior_step_names: frozenset[str] = frozenset(),
    cache_restore_steps: frozenset[str] = frozenset(),
    cache_save_steps: frozenset[str] = frozenset(),
    overrides: Mapping[str, StepPhase] | None = None,
) -> tuple[StepPhase, ClassificationBasis, EvidenceConfidence]:
    """Classify one step's lifecycle phase with explicit provenance and confidence.

    INVARIANT:
    - Authoritative phases come ONLY from explicit overrides, exact GitHub runner lifecycle steps
      (including `Post <prior>` ONLY when `<prior>` ran earlier in the same job), structured
      evidence (`CacheOperationMeasurement`), or exact `Run <action-ref>` lifecycle action names.
    - Free-form names yield at most a low-confidence `NAME_HINT`, return `MIXED` when signals
      conflict, never infer `WAIT`, and leave ambiguous/unmatched steps as `UNKNOWN`.
    """
    if overrides and name in overrides:
        return overrides[name], ClassificationBasis.EXPLICIT_OVERRIDE, EvidenceConfidence.AUTHORITATIVE
    stripped = name.strip()
    if stripped in {"Set up job", "Initialize containers"}:
        return StepPhase.SETUP, ClassificationBasis.EXACT_LIFECYCLE, EvidenceConfidence.AUTHORITATIVE
    if stripped in {"Complete job", "Stop containers"}:
        return StepPhase.TEARDOWN, ClassificationBasis.EXACT_LIFECYCLE, EvidenceConfidence.AUTHORITATIVE
    if stripped.startswith("Post ") and stripped[5:] in prior_step_names:
        return StepPhase.TEARDOWN, ClassificationBasis.EXACT_LIFECYCLE, EvidenceConfidence.AUTHORITATIVE
    if name in cache_restore_steps and name not in cache_save_steps:
        return StepPhase.SETUP, ClassificationBasis.STRUCTURED_EVIDENCE, EvidenceConfidence.AUTHORITATIVE
    if name in cache_save_steps and name not in cache_restore_steps:
        return StepPhase.TEARDOWN, ClassificationBasis.STRUCTURED_EVIDENCE, EvidenceConfidence.AUTHORITATIVE
    if (action_phase := _known_action_phase(stripped)) is not None:
        return action_phase, ClassificationBasis.KNOWN_ACTION, EvidenceConfidence.AUTHORITATIVE
    # Planning/orchestration steps (e.g. "Plan pytest shards") stay unknown from name alone:
    # mentioning a tool name does not establish test execution or a single lifecycle phase.
    if _AMBIGUOUS_ORCHESTRATION_PREFIX.match(stripped):
        return StepPhase.UNKNOWN, ClassificationBasis.UNCLASSIFIED, EvidenceConfidence.UNKNOWN
    matched: list[StepPhase] = []
    if _SETUP_HINT.search(stripped):
        matched.append(StepPhase.SETUP)
    if _WORK_HINT.search(stripped):
        matched.append(StepPhase.WORK)
    if _TEARDOWN_HINT.search(stripped):
        matched.append(StepPhase.TEARDOWN)
    if len(matched) > 1:
        return StepPhase.MIXED, ClassificationBasis.NAME_HINT, EvidenceConfidence.LOW
    if len(matched) == 1:
        return matched[0], ClassificationBasis.NAME_HINT, EvidenceConfidence.LOW
    return StepPhase.UNKNOWN, ClassificationBasis.UNCLASSIFIED, EvidenceConfidence.UNKNOWN


def merge_intervals(intervals: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    """Return sorted disjoint [start, end] intervals with end > start."""
    valid = sorted((start, end) for start, end in intervals if end > start)
    if not valid:
        return []
    merged: list[tuple[float, float]] = [valid[0]]
    for start, end in valid[1:]:
        prev_start, prev_end = merged[-1]
        if start <= prev_end:
            merged[-1] = (prev_start, max(prev_end, end))
        else:
            merged.append((start, end))
    return merged


def _union_seconds(intervals: Sequence[tuple[float, float]]) -> float:
    return sum(end - start for start, end in merge_intervals(intervals))


def _overlap_with_peers(target: tuple[float, float], peers: Sequence[tuple[float, float]]) -> float:
    t_start, t_end = target
    clipped = [
        (max(t_start, p_start), min(t_end, p_end))
        for p_start, p_end in peers
        if min(t_end, p_end) > max(t_start, p_start)
    ]
    return _union_seconds(clipped)


def _step_interval_epoch(step: ObservedStepV1) -> tuple[float, float] | None:
    if step.conclusion == "skipped" or step.wall_seconds is None or step.started_at is None:
        return None
    start = step.started_at.timestamp()
    if step.completed_at is not None and step.completed_at >= step.started_at:
        return start, step.completed_at.timestamp()
    return start, (step.started_at + timedelta(seconds=step.wall_seconds)).timestamp()


def _coverage_status(covered: float, expected: float | None) -> EvidenceStatus:
    if covered <= 0:
        return EvidenceStatus.UNAVAILABLE
    if expected is None or expected <= 0:
        return EvidenceStatus.PARTIAL
    if covered >= expected - COMPLETE_COVERAGE_TOLERANCE_SECONDS or covered / expected >= COMPLETE_COVERAGE_RATIO:
        return EvidenceStatus.COMPLETE
    return EvidenceStatus.PARTIAL


def _resolve_step_cpu_map(
    job: ObservedJobV1,
    allocation: RunnerCpuAllocation | None,
    provider_steps: Mapping[int, Mapping[int, StepCpuAllocation]],
) -> dict[int, StepCpuAllocation]:
    if allocation is not None and allocation.steps:
        return {row.step_number: row for row in allocation.steps}
    return dict(provider_steps.get(job.job_id, {}))


def _extract_provider_step_cpu(report: CiObservabilityReportV1) -> dict[int, dict[int, StepCpuAllocation]]:
    """Recover provider-neutral per-step CPU from persisted ProviderEvidence during offline replay.

    INVARIANT: Restricts step attribution to the exact same run/attempt/job and observed step_number.
    """
    from ci_esta.ci_observability.models import StepCpuAllocation
    from ci_esta.ci_observability.providers import read_evidence

    jobs_by_id = {job.job_id: job for job in report.latest_attempt_jobs}
    result: dict[int, dict[int, StepCpuAllocation]] = {}
    for evidence in read_evidence(report):
        for job_id, sample in evidence.jobs.items():
            job = jobs_by_id.get(job_id)
            if job is None:
                continue
            if sample.job_id is not None and sample.job_id != job.job_id:
                continue
            if sample.run_attempt is not None and sample.run_attempt != job.run_attempt:
                continue
            expected_run_id = job.source_run_id if job.source_run_id is not None else report.provenance.run_id
            if sample.source_run_id is not None and sample.source_run_id != expected_run_id:
                continue
            rows = sample.step_resources()
            if not rows:
                continue
            valid_step_numbers = {step.number for step in job.steps}
            bucket = result.setdefault(job_id, {})
            for row in rows:
                if row.measured_seconds <= 0:
                    continue
                if valid_step_numbers and row.step_number not in valid_step_numbers:
                    continue
                bucket.setdefault(
                    row.step_number,
                    StepCpuAllocation(
                        step_number=row.step_number,
                        step_name=row.step_name,
                        covered_seconds=row.measured_seconds,
                        used_core_seconds=round(row.avg_cores * row.measured_seconds, 6),
                        peak_sampled_cores=row.peak_cores,
                        source=CpuSource.PROVIDER_TELEMETRY,
                    ),
                )
    return result


def _cache_steps_for_job(
    report: CiObservabilityReportV1, job: ObservedJobV1
) -> tuple[frozenset[str], frozenset[str]]:
    """Extract restore/save step names from CacheOperationMeasurement when job identity is exact."""
    same_name_jobs = [item for item in report.latest_attempt_jobs if item.name == job.name]
    if len(same_name_jobs) != 1:
        return frozenset(), frozenset()
    restores: set[str] = set()
    saves: set[str] = set()
    for item in report.measurements:
        if not isinstance(item, CacheOperationMeasurement):
            continue
        if item.job != job.name or item.run_attempt != job.run_attempt:
            continue
        if item.restore_step:
            restores.add(item.restore_step)
        if item.save_step:
            saves.add(item.save_step)
    return frozenset(restores), frozenset(saves)


def _match_shard_pool(
    pool: ShardPoolMeasurement, jobs: Sequence[ObservedJobV1]
) -> tuple[ShardPoolMatchStatus, ObservedJobV1 | None]:
    """Match a shard pool to one non-skipped job ONLY on exact, unambiguous identity.

    INVARIANT: Never uses fuzzy, case-insensitive, or family-prefix guesses when job names differ.
    """
    candidates = [job for job in jobs if job.conclusion != "skipped"]
    if not candidates:
        return ShardPoolMatchStatus.UNMATCHED, None
    exact = [job for job in candidates if job.name == pool.pool]
    if len(exact) == 1:
        return ShardPoolMatchStatus.MATCHED, exact[0]
    if len(exact) > 1:
        return ShardPoolMatchStatus.AMBIGUOUS, None
    prefix, sep, suffix = pool.pool.partition(":")
    if sep and prefix and suffix:
        formatted = f"{prefix} ({suffix})"
        by_formatted = [job for job in candidates if job.name == formatted]
        if len(by_formatted) == 1:
            return ShardPoolMatchStatus.MATCHED, by_formatted[0]
        if len(by_formatted) > 1:
            return ShardPoolMatchStatus.AMBIGUOUS, None
        by_prefix = [job for job in candidates if job.name == prefix]
        if len(by_prefix) == 1:
            return ShardPoolMatchStatus.MATCHED, by_prefix[0]
        if len(by_prefix) > 1:
            return ShardPoolMatchStatus.AMBIGUOUS, None
    return ShardPoolMatchStatus.UNMATCHED, None


def _analyze_shard_pools(
    report: CiObservabilityReportV1,
    allocations_by_key: Mapping[tuple[int, int], RunnerCpuAllocation],
) -> tuple[list[ShardPoolDiagnosticsV1], dict[int, list[ShardPoolDiagnosticsV1]], list[str]]:
    pools = [item for item in report.measurements if isinstance(item, ShardPoolMeasurement)]
    all_pools: list[ShardPoolDiagnosticsV1] = []
    by_job: dict[int, list[ShardPoolDiagnosticsV1]] = {}
    gaps: list[str] = []
    for pool in pools:
        match_status, matched_job = _match_shard_pool(pool, report.latest_attempt_jobs)
        if match_status != ShardPoolMatchStatus.MATCHED:
            gaps.append(f"shard_pool_job_{match_status.value}:{pool.pool}")
        durations = [shard.seconds for shard in pool.shards]
        med = median(durations) if durations else 0.0
        tail_ratio = round(max(durations) / med, 3) if durations and med > 0 else None
        indices = sorted(shard.index for shard in pool.shards)
        complete = indices == list(range(1, pool.configured_shards + 1))
        if not complete:
            gaps.append(f"shard_pool_incomplete:{pool.pool}")
        slots_per_core: float | None = None
        if matched_job is not None:
            alloc = matched_job.cpu_allocation or allocations_by_key.get((matched_job.job_id, matched_job.run_attempt))
            if alloc is not None:
                slots_per_core = round(len(pool.shards) / alloc.cores, 3)
        diag = ShardPoolDiagnosticsV1(
            pool=pool.pool,
            configured_shards=pool.configured_shards,
            measured_shards=len(pool.shards),
            complete_configured_shards=complete,
            visible_cpu_count=pool.cpu_count,
            wall_seconds=round(pool.wall_seconds, 3),
            active_shard_seconds=round(pool.active_seconds, 3),
            overlap_seconds=round(max(0.0, pool.active_seconds - pool.wall_seconds), 3),
            capacity_slot_seconds=round(pool.capacity_seconds, 3),
            idle_slot_seconds=round(max(0.0, pool.capacity_seconds - pool.active_seconds), 3),
            slot_occupancy=round(pool.active_seconds / pool.capacity_seconds, 4) if pool.capacity_seconds > 0 else None,
            effective_active_slots=round(pool.active_seconds / pool.wall_seconds, 3) if pool.wall_seconds > 0 else None,
            tail_to_median_ratio=tail_ratio,
            match_status=match_status,
            matched_job_id=matched_job.job_id if matched_job is not None else None,
            matched_job_name=matched_job.name if matched_job is not None else None,
            slots_per_allocated_core=slots_per_core,
        )
        all_pools.append(diag)
        if matched_job is not None:
            by_job.setdefault(matched_job.job_id, []).append(diag)
    return all_pools, by_job, gaps


def _build_step_diagnostics(
    job: ObservedJobV1,
    step_cpu_map: Mapping[int, StepCpuAllocation],
    allocated_cores: float | None,
    cache_restore_steps: frozenset[str],
    cache_save_steps: frozenset[str],
    step_phase_overrides: Mapping[str, StepPhase] | None,
) -> tuple[list[StepDiagnosticsV1], dict[int, tuple[float, float]], list[tuple[float, float]]]:
    job_start = job.started_at.timestamp() if job.started_at is not None else None
    job_end = (
        job.completed_at.timestamp()
        if job.completed_at is not None
        else (job_start + job.wall_seconds if job_start is not None and job.wall_seconds is not None else None)
    )
    step_diags: list[StepDiagnosticsV1] = []
    step_intervals: dict[int, tuple[float, float]] = {}
    clamped: list[tuple[float, float]] = []
    seen_names: set[str] = set()
    for step in sorted(job.steps, key=lambda item: item.number):
        phase, basis, confidence = classify_step_phase(
            step.name,
            prior_step_names=frozenset(seen_names),
            cache_restore_steps=cache_restore_steps,
            cache_save_steps=cache_save_steps,
            overrides=step_phase_overrides,
        )
        seen_names.add(step.name.strip())
        interval = _step_interval_epoch(step)
        start_off: float | None = None
        end_off: float | None = None
        if interval is not None:
            step_intervals[step.number] = interval
            if job_start is not None:
                start_off = round(interval[0] - job_start, 3)
                end_off = round(interval[1] - job_start, 3)
                if job_end is not None:
                    c_start, c_end = max(interval[0], job_start), min(interval[1], job_end)
                    if c_end > c_start:
                        clamped.append((c_start, c_end))
        scpu = step_cpu_map.get(step.number)
        avg_cores = scpu.average_cores if scpu is not None else None
        util = round(avg_cores / allocated_cores, 4) if avg_cores is not None and allocated_cores else None
        step_diags.append(
            StepDiagnosticsV1(
                number=step.number,
                name=step.name,
                phase=phase,
                classification_basis=basis,
                classification_confidence=confidence,
                status=step.status,
                conclusion=step.conclusion,
                timing_status=step.timing_status,
                wall_seconds=step.wall_seconds,
                start_offset_seconds=start_off,
                end_offset_seconds=end_off,
                cpu_covered_seconds=round(scpu.covered_seconds, 3) if scpu is not None else 0.0,
                used_core_seconds=(
                    round(scpu.used_core_seconds, 6)
                    if scpu is not None and scpu.used_core_seconds is not None
                    else None
                ),
                average_cores=avg_cores,
                utilization_ratio=util,
                peak_sampled_cores=(
                    round(scpu.peak_sampled_cores, 3)
                    if scpu is not None and scpu.peak_sampled_cores is not None
                    else None
                ),
                cpu_source=scpu.source if scpu is not None else None,
            )
        )
    return step_diags, step_intervals, clamped


def _compute_step_gaps(
    job: ObservedJobV1,
    step_diags: Sequence[StepDiagnosticsV1],
    step_intervals: Mapping[int, tuple[float, float]],
    clamped_intervals: Sequence[tuple[float, float]],
    missing: list[str],
) -> _StepGapAccounting:
    active_steps = [item for item in step_diags if item.conclusion != "skipped"]
    timed_steps = [item for item in active_steps if item.wall_seconds is not None]
    untimed_steps = [item for item in active_steps if item.wall_seconds is None]
    if not active_steps or not timed_steps:
        missing.append("step_timestamps_unavailable")
        return _StepGapAccounting(step_timing_status=EvidenceStatus.UNAVAILABLE)
    if untimed_steps or any(item.timing_status == TimingStatus.ACCRUED for item in timed_steps):
        status = EvidenceStatus.PARTIAL
        missing.append("partial_step_timestamps")
    else:
        status = EvidenceStatus.COMPLETE
    summed = round(sum(item.wall_seconds or 0.0 for item in timed_steps), 3)
    all_intervals = list(step_intervals.values())
    covered_wall = round(_union_seconds(all_intervals), 3) if all_intervals else 0.0
    step_overlap = round(max(0.0, summed - covered_wall), 3)
    job_start = job.started_at.timestamp() if job.started_at is not None else None
    job_end = (
        job.completed_at.timestamp()
        if job.completed_at is not None
        else (job_start + job.wall_seconds if job_start is not None and job.wall_seconds is not None else None)
    )
    if job.wall_seconds is None or job_start is None or job_end is None:
        return _StepGapAccounting(
            step_timing_status=status,
            summed_step_seconds=summed,
            covered_step_wall_seconds=covered_wall,
            step_overlap_seconds=step_overlap,
        )
    merged = merge_intervals(clamped_intervals)
    clamped_covered = sum(end - start for start, end in merged)
    unaccounted = round(max(0.0, job.wall_seconds - clamped_covered), 3)
    if merged:
        pre = round(max(0.0, merged[0][0] - job_start), 3)
        inter = round(sum(max(0.0, b[0] - a[1]) for a, b in pairwise(merged)), 3)
        post = round(max(0.0, job_end - merged[-1][1]), 3)
    else:
        pre, inter, post = round(job.wall_seconds, 3), 0.0, 0.0
    return _StepGapAccounting(
        step_timing_status=status,
        summed_step_seconds=summed,
        covered_step_wall_seconds=covered_wall,
        step_overlap_seconds=step_overlap,
        unaccounted_gap_seconds=unaccounted,
        pre_first_step_gap_seconds=pre,
        inter_step_gap_seconds=inter,
        post_last_step_gap_seconds=post,
    )


def _build_phase_diagnostics(
    job: ObservedJobV1,
    step_diags: Sequence[StepDiagnosticsV1],
    step_intervals: Mapping[int, tuple[float, float]],
    allocated_cores: float | None,
) -> list[PhaseDiagnosticsV1]:
    phases: list[PhaseDiagnosticsV1] = []
    for phase in PHASE_ORDER:
        members = [item for item in step_diags if item.phase == phase]
        if not members:
            continue
        skipped = [item for item in members if item.conclusion == "skipped"]
        active = [item for item in members if item.conclusion != "skipped"]
        timed = [item for item in active if item.wall_seconds is not None]
        untimed = [item for item in active if item.wall_seconds is None]
        intervals = [step_intervals[item.number] for item in timed if item.number in step_intervals]
        auth_intervals = [
            step_intervals[item.number]
            for item in timed
            if item.classification_confidence == EvidenceConfidence.AUTHORITATIVE and item.number in step_intervals
        ]
        hint_intervals = [
            step_intervals[item.number]
            for item in timed
            if item.classification_confidence == EvidenceConfidence.LOW and item.number in step_intervals
        ]
        summed = round(sum(item.wall_seconds or 0.0 for item in timed), 3) if timed else None
        wall = round(_union_seconds(intervals), 3) if intervals else (0.0 if timed else None)
        auth_wall = round(_union_seconds(auth_intervals), 3) if auth_intervals else (0.0 if timed else None)
        hint_wall = round(_union_seconds(hint_intervals), 3) if hint_intervals else (0.0 if timed else None)
        overlap = round(max(0.0, summed - wall), 3) if summed is not None and wall is not None else None
        share = (
            round(wall / job.wall_seconds, 4)
            if wall is not None and job.wall_seconds is not None and job.wall_seconds > 0
            else None
        )
        cpu_measured = [item for item in active if item.cpu_covered_seconds > 0 and item.used_core_seconds is not None]
        cpu_cov = round(sum(item.cpu_covered_seconds for item in cpu_measured), 3)
        used = round(sum(item.used_core_seconds or 0.0 for item in cpu_measured), 6) if cpu_measured else None
        unused = (
            round(cpu_cov * allocated_cores - used, 6)
            if allocated_cores is not None and used is not None and cpu_cov > 0
            else None
        )
        avg_cores = round(used / cpu_cov, 3) if used is not None and cpu_cov > 0 else None
        util = round(avg_cores / allocated_cores, 4) if avg_cores is not None and allocated_cores else None
        cov_ratio = round(min(1.0, cpu_cov / wall), 4) if wall is not None and wall > 0 else None
        peaks = [item for item in active if item.peak_sampled_cores is not None]
        peak_step = max(peaks, key=lambda item: (item.peak_sampled_cores or 0.0, -item.number), default=None)
        phases.append(
            PhaseDiagnosticsV1(
                phase=phase,
                step_count=len(active),
                timed_step_count=len(timed),
                untimed_step_count=len(untimed),
                skipped_step_count=len(skipped),
                summed_step_seconds=summed,
                wall_seconds=wall,
                authoritative_wall_seconds=auth_wall,
                hinted_wall_seconds=hint_wall,
                overlap_seconds=overlap,
                share_of_job_wall=share,
                cpu_status=_coverage_status(cpu_cov, wall),
                cpu_covered_seconds=cpu_cov,
                cpu_coverage_ratio=cov_ratio,
                used_core_seconds=used,
                unused_core_seconds=unused,
                average_cores=avg_cores,
                utilization_ratio=util,
                peak_sampled_cores=peak_step.peak_sampled_cores if peak_step is not None else None,
                peak_step_number=peak_step.number if peak_step is not None else None,
                peak_step_name=peak_step.name if peak_step is not None else None,
            )
        )
    return phases


def _build_job_cpu_diagnostics(
    job: ObservedJobV1,
    allocation: RunnerCpuAllocation | None,
    step_diags: Sequence[StepDiagnosticsV1],
    phases: Sequence[PhaseDiagnosticsV1],
    missing: list[str],
) -> JobCpuDiagnosticsV1:
    step_cov = round(sum(item.cpu_covered_seconds for item in step_diags), 3)
    step_status = _coverage_status(step_cov, job.wall_seconds)
    if allocation is None:
        if job.conclusion != "skipped" and job.wall_seconds is not None:
            missing.append("cpu_reservation_unknown")
        return JobCpuDiagnosticsV1(
            status=EvidenceStatus.UNAVAILABLE,
            step_cpu_status=step_status,
            step_cpu_covered_seconds=step_cov,
        )
    covered = round(allocation.covered_seconds, 3)
    used = round(allocation.used_core_seconds, 6) if allocation.used_core_seconds is not None else None
    unused = round(allocation.unused_core_seconds, 6) if allocation.unused_core_seconds is not None else None
    avg_cores = round(used / covered, 3) if used is not None and covered > 0 else None
    util = round(avg_cores / allocation.cores, 4) if avg_cores is not None else None
    cov_ratio = round(min(1.0, covered / allocation.occupied_seconds), 4) if allocation.occupied_seconds > 0 else None
    peak = round(allocation.peak_sampled_cores, 3) if allocation.peak_sampled_cores is not None else None
    peak_util = round(peak / allocation.cores, 4) if peak is not None else None
    step_by_num = {item.number: item for item in step_diags}
    peak_step_num = allocation.peak_step_number
    peak_step_name = allocation.peak_step_name
    # INVARIANT: Keep peak_phase None unless a single step's measured peak explicitly matches.
    if peak is not None and peak_step_num is None:
        matching_peaks = [
            item for item in step_diags
            if item.peak_sampled_cores is not None and abs(item.peak_sampled_cores - peak) <= 1e-3
        ]
        if len(matching_peaks) == 1:
            peak_step_num = matching_peaks[0].number
            peak_step_name = matching_peaks[0].name
    peak_step = step_by_num.get(peak_step_num) if peak_step_num is not None else None
    peak_phase = peak_step.phase if peak_step is not None else None
    peak_phase_conf = peak_step.classification_confidence if peak_step is not None else None
    status = _coverage_status(covered, allocation.occupied_seconds)
    if status == EvidenceStatus.UNAVAILABLE:
        missing.append("cpu_usage_unavailable")
    elif status == EvidenceStatus.PARTIAL:
        missing.append("partial_cpu_coverage")
    if step_status == EvidenceStatus.UNAVAILABLE and any(p.timed_step_count > 0 for p in phases):
        missing.append("step_cpu_unavailable")
    if peak is None and status != EvidenceStatus.UNAVAILABLE:
        missing.append("peak_cpu_unavailable")
    elif peak is not None and peak_step_num is None:
        missing.append("peak_step_attribution_unavailable")
    return JobCpuDiagnosticsV1(
        status=status,
        pool=allocation.pool,
        allocated_cores=allocation.cores,
        occupied_seconds=round(allocation.occupied_seconds, 3),
        allocated_core_seconds=round(allocation.allocated_core_seconds, 3),
        covered_seconds=covered,
        coverage_ratio=cov_ratio,
        coverage_scope=allocation.coverage_scope,
        source=allocation.source,
        used_core_seconds=used,
        unused_core_seconds=unused,
        average_cores=avg_cores,
        utilization_ratio=util,
        peak_sampled_cores=peak,
        peak_utilization_ratio=peak_util,
        peak_scope=allocation.peak_scope,
        peak_phase=peak_phase,
        peak_phase_confidence=peak_phase_conf,
        peak_step_number=peak_step_num,
        peak_step_name=peak_step_name,
        peak_source=allocation.peak_source,
        step_cpu_status=step_status,
        step_cpu_covered_seconds=step_cov,
    )


def _analyze_job(
    report: CiObservabilityReportV1,
    job: ObservedJobV1,
    allocation: RunnerCpuAllocation | None,
    step_cpu_map: Mapping[int, StepCpuAllocation],
    cp_diag: JobCriticalPathDiagnosticsV1,
    matched_pools: list[ShardPoolDiagnosticsV1],
    peer_intervals: Sequence[tuple[float, float]],
    step_phase_overrides: Mapping[str, StepPhase] | None,
) -> JobDiagnosticsV1:
    if job.conclusion == "skipped":
        return JobDiagnosticsV1(
            job_id=job.job_id,
            name=job.name,
            run_attempt=job.run_attempt,
            status=job.status,
            conclusion=job.conclusion,
            timing_status=job.timing_status,
            step_timing_status=EvidenceStatus.UNAVAILABLE,
            critical_path=cp_diag,
            shard_pools=matched_pools,
        )
    missing: list[str] = []
    if job.timing_status == TimingStatus.ACCRUED:
        missing.append("accrued_job_timing")
    if job.wall_seconds is None:
        missing.append("job_wall_unavailable")
    if job.queue_seconds is None and job.started_at is not None:
        missing.append("queue_time_unavailable")
    if cp_diag.status == EvidenceStatus.UNAVAILABLE:
        missing.append("critical_path_unavailable")
    elif cp_diag.post_prerequisite_delay_seconds and cp_diag.handoff_delay_seconds is None:
        missing.append("handoff_vs_queue_split_unavailable")

    allocated_cores = allocation.cores if allocation is not None else None
    restores, saves = _cache_steps_for_job(report, job)
    step_diags, step_intervals, clamped = _build_step_diagnostics(
        job, step_cpu_map, allocated_cores, restores, saves, step_phase_overrides
    )
    gaps = _compute_step_gaps(job, step_diags, step_intervals, clamped, missing)
    phases = _build_phase_diagnostics(job, step_diags, step_intervals, allocated_cores)
    auth_non_work_intervals = [
        step_intervals[item.number]
        for item in step_diags
        if item.conclusion != "skipped"
        and item.classification_confidence == EvidenceConfidence.AUTHORITATIVE
        and item.phase in {StepPhase.SETUP, StepPhase.WAIT, StepPhase.TEARDOWN}
        and item.number in step_intervals
    ]
    auth_non_work = (
        round(_union_seconds(auth_non_work_intervals), 3)
        if auth_non_work_intervals
        else (0.0 if gaps.step_timing_status != EvidenceStatus.UNAVAILABLE else None)
    )
    if any(item.conclusion != "skipped" and item.phase == StepPhase.UNKNOWN for item in step_diags):
        missing.append("unclassified_steps_present")
    if any(item.conclusion != "skipped" and item.phase == StepPhase.MIXED for item in step_diags):
        missing.append("mixed_phase_steps_present")
    cpu_diag = _build_job_cpu_diagnostics(job, allocation, step_diags, phases, missing)
    job_overlap_peers: float | None = None
    if (
        job.start_offset_seconds is not None
        and job.end_offset_seconds is not None
        and job.end_offset_seconds > job.start_offset_seconds
    ):
        job_overlap_peers = round(
            _overlap_with_peers((job.start_offset_seconds, job.end_offset_seconds), peer_intervals), 3
        )
    return JobDiagnosticsV1(
        job_id=job.job_id,
        name=job.name,
        run_attempt=job.run_attempt,
        status=job.status,
        conclusion=job.conclusion,
        timing_status=job.timing_status,
        wall_seconds=job.wall_seconds,
        start_offset_seconds=job.start_offset_seconds,
        end_offset_seconds=job.end_offset_seconds,
        queued_offset_seconds=job.queued_offset_seconds,
        queue_seconds=job.queue_seconds,
        step_timing_status=gaps.step_timing_status,
        summed_step_seconds=gaps.summed_step_seconds,
        covered_step_wall_seconds=gaps.covered_step_wall_seconds,
        step_overlap_seconds=gaps.step_overlap_seconds,
        unaccounted_gap_seconds=gaps.unaccounted_gap_seconds,
        pre_first_step_gap_seconds=gaps.pre_first_step_gap_seconds,
        inter_step_gap_seconds=gaps.inter_step_gap_seconds,
        post_last_step_gap_seconds=gaps.post_last_step_gap_seconds,
        authoritative_non_work_seconds=auth_non_work,
        overlap_with_other_jobs_seconds=job_overlap_peers,
        phases=phases,
        steps=step_diags,
        cpu=cpu_diag,
        critical_path=cp_diag,
        shard_pools=matched_pools,
        missing_evidence=list(dict.fromkeys(missing)),
    )


def _build_critical_path_map(
    report: CiObservabilityReportV1,
) -> tuple[EvidenceStatus, str, dict[str, JobCriticalPathDiagnosticsV1], list[str], list[str]]:
    cp = report.critical_path
    if cp is None:
        return EvidenceStatus.UNAVAILABLE, "Critical-path graph was not provided", {}, [], []
    if cp.status != "complete":
        return EvidenceStatus.UNAVAILABLE, cp.reason or "Critical-path analysis unavailable", {}, [], []
    queued_offsets = {job.name: job.queued_offset_seconds for job in report.latest_attempt_jobs}
    nodes: list[PathNode] = hydrate_observed_nodes(cp, queued_offsets)
    observed_set = set(cp.observed_path)
    execution_set = set(cp.execution_path)
    downstream: dict[str, list[str]] = {}
    for node in nodes:
        if node.blocking_prerequisite is not None:
            downstream.setdefault(node.blocking_prerequisite, []).append(node.name)
    by_name: dict[str, JobCriticalPathDiagnosticsV1] = {}
    for node in nodes:
        by_name[node.name] = JobCriticalPathDiagnosticsV1(
            status=EvidenceStatus.COMPLETE,
            in_gate_ancestry=True,
            on_observed_critical_path=node.name in observed_set,
            on_execution_critical_path=node.name in execution_set,
            observed_slack_seconds=node.observed_slack_seconds,
            execution_slack_seconds=round(node.slack_seconds, 3),
            blocking_prerequisite=node.blocking_prerequisite,
            upstream_wait_seconds=node.ready_offset_seconds,
            post_prerequisite_delay_seconds=round(node.delay_seconds, 3),
            handoff_delay_seconds=node.handoff_delay_seconds,
            queue_seconds=node.queue_seconds,
            downstream_blocked_jobs=sorted(downstream.get(node.name, [])),
        )
    for job in report.latest_attempt_jobs:
        if job.name not in by_name:
            by_name[job.name] = JobCriticalPathDiagnosticsV1(
                status=EvidenceStatus.UNAVAILABLE,
                in_gate_ancestry=False,
            )
    return EvidenceStatus.COMPLETE, "", by_name, list(cp.observed_path), list(cp.execution_path)


def _timing_findings(
    job: JobDiagnosticsV1,
    required_gate_names: frozenset[str],
) -> list[BottleneckFindingV1]:
    """Emit timing findings backed strictly by DAG, timestamps, or authoritative lifecycle steps.

    INVARIANT: Low-confidence step name hints NEVER authorize timing or overhead findings.
    """
    assert job.wall_seconds is not None
    findings: list[BottleneckFindingV1] = []
    cp = job.critical_path
    on_cp, slack = cp.on_observed_critical_path, cp.observed_slack_seconds

    if (
        cp.status == EvidenceStatus.COMPLETE
        and cp.upstream_wait_seconds
        and cp.blocking_prerequisite is not None
        and job.name not in required_gate_names
        and job.wall_seconds >= UPSTREAM_WAIT_MIN_JOB_WALL_SECONDS
    ):
        finish_span = cp.upstream_wait_seconds + (cp.post_prerequisite_delay_seconds or 0.0) + job.wall_seconds
        wait_share = cp.upstream_wait_seconds / finish_span if finish_span > 0 else 0.0
        if cp.upstream_wait_seconds >= UPSTREAM_WAIT_MIN_SECONDS and wait_share >= UPSTREAM_WAIT_MIN_SHARE:
            findings.append(
                BottleneckFindingV1(
                    kind=BottleneckKind.UPSTREAM_HANDOFF_WAIT,
                    scope="job",
                    job_id=job.job_id,
                    job_name=job.name,
                    phase=StepPhase.WAIT,
                    on_observed_critical_path=on_cp,
                    observed_slack_seconds=slack,
                    impact_seconds=round(cp.upstream_wait_seconds, 3),
                    ratio=round(wait_share, 4),
                    summary=(
                        f"{job.name} ({job.wall_seconds:g}s wall) waited {cp.upstream_wait_seconds:g}s on "
                        f"upstream prerequisite {cp.blocking_prerequisite} ({wait_share:.0%} of its completion time)"
                    ),
                )
            )
    if cp.handoff_delay_seconds is not None and cp.handoff_delay_seconds >= HANDOFF_DELAY_MIN_SECONDS:
        if cp.blocking_prerequisite is not None:
            findings.append(
                BottleneckFindingV1(
                    kind=BottleneckKind.PREREQUISITE_HANDOFF_DELAY,
                    scope="job",
                    job_id=job.job_id,
                    job_name=job.name,
                    phase=StepPhase.WAIT,
                    on_observed_critical_path=on_cp,
                    observed_slack_seconds=slack,
                    impact_seconds=round(cp.handoff_delay_seconds, 3),
                    summary=(
                        f"{job.name} had {cp.handoff_delay_seconds:g}s scheduling handoff delay between "
                        f"{cp.blocking_prerequisite} completion and job creation"
                    ),
                )
            )
        else:
            findings.append(
                BottleneckFindingV1(
                    kind=BottleneckKind.WORKFLOW_SCHEDULING_DELAY,
                    scope="job",
                    job_id=job.job_id,
                    job_name=job.name,
                    phase=StepPhase.WAIT,
                    on_observed_critical_path=on_cp,
                    observed_slack_seconds=slack,
                    impact_seconds=round(cp.handoff_delay_seconds, 3),
                    summary=(
                        f"{job.name} had {cp.handoff_delay_seconds:g}s workflow scheduling delay "
                        f"before job creation"
                    ),
                )
            )
    queue_s = cp.queue_seconds if cp.queue_seconds is not None else job.queue_seconds
    if queue_s is not None and queue_s >= RUNNER_QUEUE_MIN_SECONDS:
        findings.append(
            BottleneckFindingV1(
                kind=BottleneckKind.RUNNER_QUEUE_WAIT,
                scope="job",
                job_id=job.job_id,
                job_name=job.name,
                phase=StepPhase.WAIT,
                on_observed_critical_path=on_cp,
                observed_slack_seconds=slack,
                impact_seconds=round(queue_s, 3),
                summary=f"{job.name} waited {queue_s:g}s in runner queue before starting",
            )
        )
    # Only authoritative non-work lifecycle/structured steps + observed gaps authorize overhead findings.
    if job.authoritative_non_work_seconds is not None and job.wall_seconds > 0:
        non_work_total = job.authoritative_non_work_seconds + (job.unaccounted_gap_seconds or 0.0)
        non_work_share = min(1.0, non_work_total / job.wall_seconds)
        has_other_timed_step = any(
            step.conclusion != "skipped"
            and step.wall_seconds is not None
            and step.wall_seconds > 0
            and not (
                step.classification_confidence == EvidenceConfidence.AUTHORITATIVE
                and step.phase in {StepPhase.SETUP, StepPhase.WAIT, StepPhase.TEARDOWN}
            )
            for step in job.steps
        )
        if has_other_timed_step and non_work_total >= NON_WORK_OVERHEAD_MIN_SECONDS and non_work_share >= NON_WORK_OVERHEAD_MIN_SHARE:
            findings.append(
                BottleneckFindingV1(
                    kind=BottleneckKind.NON_WORK_PHASE_OVERHEAD,
                    scope="job",
                    job_id=job.job_id,
                    job_name=job.name,
                    on_observed_critical_path=on_cp,
                    observed_slack_seconds=slack,
                    impact_seconds=round(non_work_total, 3),
                    ratio=round(non_work_share, 4),
                    summary=(
                        f"{job.name} spent {non_work_total:g}s of {job.wall_seconds:g}s ({non_work_share:.0%}) "
                        f"in authoritative setup/teardown and untimed gaps"
                    ),
                )
            )
    if job.unaccounted_gap_seconds is not None and job.wall_seconds > 0:
        gap_share = job.unaccounted_gap_seconds / job.wall_seconds
        if job.unaccounted_gap_seconds >= UNACCOUNTED_GAP_MIN_SECONDS and gap_share >= UNACCOUNTED_GAP_MIN_SHARE:
            findings.append(
                BottleneckFindingV1(
                    kind=BottleneckKind.UNACCOUNTED_JOB_TIME,
                    scope="job",
                    job_id=job.job_id,
                    job_name=job.name,
                    on_observed_critical_path=on_cp,
                    observed_slack_seconds=slack,
                    impact_seconds=round(job.unaccounted_gap_seconds, 3),
                    ratio=round(gap_share, 4),
                    summary=(
                        f"{job.name} had {job.unaccounted_gap_seconds:g}s ({gap_share:.0%}) of job wall "
                        f"outside timed step intervals"
                    ),
                )
            )
    return findings


def _cpu_and_occupancy_findings(job: JobDiagnosticsV1) -> list[BottleneckFindingV1]:
    """Emit CPU and occupancy findings strictly from measured counters and shard intervals.

    INVARIANT: Zero reliance on low-confidence step-name hints. Compares measured steps directly
    by their observed CPU counters and contrasts unambiguously matched shard-pool occupancy with
    measured CPU utilization.
    """
    if job.cpu.allocated_cores is None or job.cpu.allocated_cores < UNDERUTILIZED_CPU_MIN_ALLOCATED_CORES:
        return []
    findings: list[BottleneckFindingV1] = []
    on_cp, slack = job.critical_path.on_observed_critical_path, job.critical_path.observed_slack_seconds
    measured_steps = [
        step for step in job.steps
        if step.conclusion != "skipped"
        and step.cpu_covered_seconds >= UNDERUTILIZED_CPU_MIN_COVERED_SECONDS
        and step.average_cores is not None
        and step.utilization_ratio is not None
    ]
    # Pick the longest non-authoritative-non-work measured step (or longest measured step) as primary window.
    candidate_steps = [
        step for step in measured_steps
        if not (
            step.classification_confidence == EvidenceConfidence.AUTHORITATIVE
            and step.phase in {StepPhase.SETUP, StepPhase.WAIT, StepPhase.TEARDOWN}
        )
    ]
    focus_step = max(candidate_steps, key=lambda s: (s.cpu_covered_seconds, -s.number), default=None)

    if focus_step is not None and focus_step.average_cores is not None and focus_step.utilization_ratio is not None:
        # 1. Check whether a DIFFERENT step had a provably higher peak (or higher average, which bounds peak).
        other_steps = [s for s in job.steps if s.number != focus_step.number and s.conclusion != "skipped"]
        peak_step = max(
            (s for s in other_steps if s.peak_sampled_cores is not None),
            key=lambda s: (s.peak_sampled_cores or 0.0, -s.number),
            default=None,
        )
        if (
            peak_step is not None
            and peak_step.peak_sampled_cores is not None
            and focus_step.average_cores > 0
            and peak_step.peak_sampled_cores >= focus_step.average_cores * PEAK_OUTSIDE_WORK_MIN_RATIO
            and peak_step.peak_sampled_cores - focus_step.average_cores >= PEAK_OUTSIDE_WORK_MIN_DELTA_CORES
        ):
            phase_val = peak_step.phase if peak_step.classification_confidence == EvidenceConfidence.AUTHORITATIVE else None
            findings.append(
                BottleneckFindingV1(
                    kind=BottleneckKind.PEAK_CPU_OUTSIDE_STEP,
                    scope="step",
                    job_id=job.job_id,
                    job_name=job.name,
                    phase=phase_val,
                    step_number=peak_step.number,
                    step_name=peak_step.name,
                    on_observed_critical_path=on_cp,
                    observed_slack_seconds=slack,
                    impact_seconds=focus_step.wall_seconds,
                    ratio=round(peak_step.peak_sampled_cores / focus_step.average_cores, 3),
                    summary=(
                        f"{job.name} step #{peak_step.number} ({peak_step.name}) peaked at "
                        f"{peak_step.peak_sampled_cores:g} cores, while step #{focus_step.number} "
                        f"({focus_step.name}, {focus_step.cpu_covered_seconds:g}s measured) averaged "
                        f"{focus_step.average_cores:g} cores"
                    ),
                )
            )
        else:
            avg_step = max(
                (s for s in other_steps if s.average_cores is not None),
                key=lambda s: (s.average_cores or 0.0, -s.number),
                default=None,
            )
            if (
                avg_step is not None
                and avg_step.average_cores is not None
                and focus_step.average_cores > 0
                and avg_step.average_cores >= focus_step.average_cores * PEAK_OUTSIDE_WORK_MIN_RATIO
                and avg_step.average_cores - focus_step.average_cores >= PEAK_OUTSIDE_WORK_MIN_DELTA_CORES
            ):
                phase_val = avg_step.phase if avg_step.classification_confidence == EvidenceConfidence.AUTHORITATIVE else None
                peak_note = f" (job peak {job.cpu.peak_sampled_cores:g} cores)" if job.cpu.peak_sampled_cores else ""
                findings.append(
                    BottleneckFindingV1(
                        kind=BottleneckKind.PEAK_CPU_OUTSIDE_STEP,
                        scope="step",
                        job_id=job.job_id,
                        job_name=job.name,
                        phase=phase_val,
                        step_number=avg_step.number,
                        step_name=avg_step.name,
                        on_observed_critical_path=on_cp,
                        observed_slack_seconds=slack,
                        impact_seconds=focus_step.wall_seconds,
                        ratio=round(avg_step.average_cores / focus_step.average_cores, 3),
                        summary=(
                            f"{job.name} step #{avg_step.number} ({avg_step.name}) averaged "
                            f"{avg_step.average_cores:g} cores{peak_note}, while step #{focus_step.number} "
                            f"({focus_step.name}, {focus_step.cpu_covered_seconds:g}s measured) averaged "
                            f"{focus_step.average_cores:g} cores"
                        ),
                    )
                )

        # 2. Underutilized measured CPU window and occupancy-vs-CPU divergence.
        if focus_step.utilization_ratio <= UNDERUTILIZED_CPU_MAX_RATIO:
            phase_val = focus_step.phase if focus_step.classification_confidence == EvidenceConfidence.AUTHORITATIVE else None
            findings.append(
                BottleneckFindingV1(
                    kind=BottleneckKind.UNDERUTILIZED_MEASURED_CPU,
                    scope="step",
                    job_id=job.job_id,
                    job_name=job.name,
                    phase=phase_val,
                    step_number=focus_step.number,
                    step_name=focus_step.name,
                    on_observed_critical_path=on_cp,
                    observed_slack_seconds=slack,
                    impact_seconds=focus_step.wall_seconds,
                    ratio=focus_step.utilization_ratio,
                    summary=(
                        f"{job.name} step #{focus_step.number} ({focus_step.name}, "
                        f"{focus_step.cpu_covered_seconds:g}s measured) averaged "
                        f"{focus_step.average_cores:g} of {job.cpu.allocated_cores:g} allocated cores "
                        f"({focus_step.utilization_ratio:.0%})"
                    ),
                )
            )
            for pool in job.shard_pools:
                if (
                    pool.slot_occupancy is not None
                    and pool.slot_occupancy >= OCCUPANCY_DIVERGENCE_MIN_OCCUPANCY
                    and focus_step.utilization_ratio <= OCCUPANCY_DIVERGENCE_MAX_CPU_UTILIZATION
                ):
                    findings.append(
                        BottleneckFindingV1(
                            kind=BottleneckKind.OCCUPANCY_CPU_DIVERGENCE,
                            scope="shard_pool",
                            job_id=job.job_id,
                            job_name=job.name,
                            step_number=focus_step.number,
                            step_name=focus_step.name,
                            pool=pool.pool,
                            on_observed_critical_path=on_cp,
                            observed_slack_seconds=slack,
                            impact_seconds=pool.wall_seconds,
                            ratio=pool.slot_occupancy,
                            summary=(
                                f"{job.name} pool {pool.pool} had {pool.slot_occupancy:.0%} slot occupancy across "
                                f"{pool.measured_shards} shards ({pool.wall_seconds:g}s wall), while measured CPU in "
                                f"step #{focus_step.number} ({focus_step.name}) averaged {focus_step.average_cores:g} "
                                f"of {job.cpu.allocated_cores:g} cores ({focus_step.utilization_ratio:.0%})"
                            ),
                        )
                    )
    elif (
        job.cpu.utilization_ratio is not None
        and job.cpu.average_cores is not None
        and job.cpu.covered_seconds >= UNDERUTILIZED_CPU_MIN_COVERED_SECONDS
        and job.cpu.utilization_ratio <= UNDERUTILIZED_CPU_MAX_RATIO
    ):
        for pool in job.shard_pools:
            if (
                pool.slot_occupancy is not None
                and pool.slot_occupancy >= OCCUPANCY_DIVERGENCE_MIN_OCCUPANCY
                and job.cpu.utilization_ratio <= OCCUPANCY_DIVERGENCE_MAX_CPU_UTILIZATION
            ):
                findings.append(
                    BottleneckFindingV1(
                        kind=BottleneckKind.OCCUPANCY_CPU_DIVERGENCE,
                        scope="shard_pool",
                        job_id=job.job_id,
                        job_name=job.name,
                        pool=pool.pool,
                        on_observed_critical_path=on_cp,
                        observed_slack_seconds=slack,
                        impact_seconds=pool.wall_seconds,
                        ratio=pool.slot_occupancy,
                        summary=(
                            f"{job.name} pool {pool.pool} had {pool.slot_occupancy:.0%} slot occupancy across "
                            f"{pool.measured_shards} shards ({pool.wall_seconds:g}s wall), while job measured CPU "
                            f"averaged {job.cpu.average_cores:g} of {job.cpu.allocated_cores:g} cores "
                            f"({job.cpu.utilization_ratio:.0%})"
                        ),
                    )
                )
    return findings


def _shard_pool_findings(
    pools: Sequence[ShardPoolDiagnosticsV1],
    jobs_by_id: Mapping[int, JobDiagnosticsV1],
) -> list[BottleneckFindingV1]:
    findings: list[BottleneckFindingV1] = []
    for pool in pools:
        if pool.measured_shards < 2 or pool.wall_seconds < SHARD_IMBALANCE_MIN_WALL_SECONDS:
            continue
        low_occ = pool.slot_occupancy is not None and pool.slot_occupancy <= SHARD_IMBALANCE_MAX_OCCUPANCY
        high_tail = pool.tail_to_median_ratio is not None and pool.tail_to_median_ratio >= SHARD_IMBALANCE_MIN_TAIL_TO_MEDIAN
        if not (low_occ or high_tail):
            continue
        job = jobs_by_id.get(pool.matched_job_id) if pool.matched_job_id is not None else None
        on_cp = job.critical_path.on_observed_critical_path if job is not None else None
        slack = job.critical_path.observed_slack_seconds if job is not None else None
        occ_text = f"{pool.slot_occupancy:.0%}" if pool.slot_occupancy is not None else "unknown"
        tail_text = f"{pool.tail_to_median_ratio:.2f}x" if pool.tail_to_median_ratio is not None else "unknown"
        findings.append(
            BottleneckFindingV1(
                kind=BottleneckKind.SHARD_IMBALANCE,
                scope="shard_pool",
                job_id=pool.matched_job_id,
                job_name=pool.matched_job_name,
                pool=pool.pool,
                on_observed_critical_path=on_cp,
                observed_slack_seconds=slack,
                impact_seconds=pool.idle_slot_seconds,
                ratio=pool.slot_occupancy,
                summary=(
                    f"Shard pool {pool.pool} ({pool.measured_shards} shards, {pool.wall_seconds:g}s wall) "
                    f"had {occ_text} slot occupancy and {tail_text} tail/median ratio "
                    f"({pool.idle_slot_seconds:g}s idle slot-time)"
                ),
            )
        )
    return findings


def _compute_run_overlap(
    timed_jobs: Sequence[ObservedJobV1],
    job_intervals: Mapping[int, tuple[float, float]],
    missing: list[str],
) -> _RunOverlapSummary:
    if not timed_jobs:
        return _RunOverlapSummary()
    summed = round(sum(job.wall_seconds or 0.0 for job in timed_jobs), 3)
    intervals = list(job_intervals.values())
    if len(intervals) != len(timed_jobs):
        missing.append("job_offset_intervals_incomplete")
        return _RunOverlapSummary(summed_job_wall_seconds=summed)
    union_wall = round(_union_seconds(intervals), 3)
    span_wall = round(max(end for _, end in intervals) - min(start for start, _ in intervals), 3)
    overlap = round(max(0.0, summed - union_wall), 3)
    concurrency = round(summed / union_wall, 3) if union_wall > 0 else None
    return _RunOverlapSummary(
        summed_job_wall_seconds=summed,
        active_union_wall_seconds=union_wall,
        span_wall_seconds=span_wall,
        job_overlap_seconds=overlap,
        effective_concurrency=concurrency,
    )


def analyze_report(
    report: CiObservabilityReportV1,
    *,
    step_phase_overrides: Mapping[str, StepPhase] | None = None,
) -> RunDiagnosticsV1:
    """Compute provider-neutral per-phase CPU, duration, overlap and bottleneck attribution.

    Pure derivation over ``CiObservabilityReportV1``; works identically on live reports
    and offline saved v1 JSON reports without network access.
    """
    if report.collection_status.value == "unavailable":
        return RunDiagnosticsV1(
            evidence_status=EvidenceStatus.UNAVAILABLE,
            critical_path_status=EvidenceStatus.UNAVAILABLE,
            critical_path_reason="Report collection unavailable",
            timed_job_count=0,
            skipped_job_count=0,
            untimed_job_count=0,
            missing_evidence=["report_collection_unavailable"],
        )

    missing: list[str] = []
    allocations_by_key = {
        (job.job_id, job.run_attempt): job.cpu_allocation
        for job in report.billing_jobs
        if job.cpu_allocation is not None and job.source_run_id is None
    }
    provider_steps = _extract_provider_step_cpu(report)
    cp_status, cp_reason, cp_by_name, observed_path, execution_path = _build_critical_path_map(report)
    if cp_status != EvidenceStatus.COMPLETE:
        missing.append("critical_path_unavailable")

    all_pools, pools_by_job, pool_gaps = _analyze_shard_pools(report, allocations_by_key)
    missing.extend(pool_gaps)

    job_intervals = {
        job.job_id: (job.start_offset_seconds, job.end_offset_seconds)
        for job in report.latest_attempt_jobs
        if job.conclusion != "skipped"
        and job.start_offset_seconds is not None
        and job.end_offset_seconds is not None
        and job.end_offset_seconds > job.start_offset_seconds
    }
    job_diags = [
        _analyze_job(
            report=report,
            job=job,
            allocation=job.cpu_allocation or allocations_by_key.get((job.job_id, job.run_attempt)),
            step_cpu_map=_resolve_step_cpu_map(
                job,
                job.cpu_allocation or allocations_by_key.get((job.job_id, job.run_attempt)),
                provider_steps,
            ),
            cp_diag=cp_by_name.get(job.name, JobCriticalPathDiagnosticsV1()),
            matched_pools=pools_by_job.get(job.job_id, []),
            peer_intervals=[iv for jid, iv in job_intervals.items() if jid != job.job_id],
            step_phase_overrides=step_phase_overrides,
        )
        for job in report.latest_attempt_jobs
    ]

    timed_jobs = [job for job in report.latest_attempt_jobs if job.wall_seconds is not None and job.conclusion != "skipped"]
    skipped_jobs = [job for job in report.latest_attempt_jobs if job.conclusion == "skipped"]
    untimed_jobs = [job for job in report.latest_attempt_jobs if job.wall_seconds is None and job.conclusion != "skipped"]
    if untimed_jobs:
        missing.append("untimed_jobs_present")

    overlap = _compute_run_overlap(timed_jobs, job_intervals, missing)
    observed_elapsed = (
        round(report.critical_path.elapsed_seconds, 3)
        if cp_status == EvidenceStatus.COMPLETE and report.critical_path is not None and report.critical_path.elapsed_seconds is not None
        else report.attempt_elapsed_seconds
    )
    execution_cp = (
        round(report.critical_path.execution_seconds, 3)
        if cp_status == EvidenceStatus.COMPLETE and report.critical_path is not None and report.critical_path.execution_seconds is not None
        else None
    )
    cp_delay = round(max(0.0, observed_elapsed - execution_cp), 3) if observed_elapsed is not None and execution_cp is not None else None

    required_gate_names = frozenset(
        next((job.name for job in report.latest_attempt_jobs if job.job_id == gate.observed_job_id), gate.identity)
        for gate in report.required_gates
        if gate.kind.value == "actions_job"
    )
    findings: list[BottleneckFindingV1] = []
    for diag in job_diags:
        if diag.conclusion == "skipped" or diag.wall_seconds is None:
            continue
        findings.extend(_timing_findings(diag, required_gate_names))
        findings.extend(_cpu_and_occupancy_findings(diag))
    findings.extend(_shard_pool_findings(all_pools, {diag.job_id: diag for diag in job_diags}))
    findings.sort(
        key=lambda f: (
            0 if f.on_observed_critical_path is True else (1 if f.on_observed_critical_path is None else 2),
            -(f.impact_seconds or 0.0),
            f.job_name or "",
            f.kind.value,
            f.pool or "",
        )
    )

    if not timed_jobs and not skipped_jobs:
        evidence_status = EvidenceStatus.UNAVAILABLE
        missing.append("no_jobs_observed")
    elif (
        cp_status == EvidenceStatus.COMPLETE
        and not untimed_jobs
        and all(
            diag.step_timing_status == EvidenceStatus.COMPLETE and diag.cpu.status == EvidenceStatus.COMPLETE
            for diag in job_diags
            if diag.conclusion != "skipped"
        )
    ):
        evidence_status = EvidenceStatus.COMPLETE
    else:
        evidence_status = EvidenceStatus.PARTIAL

    return RunDiagnosticsV1(
        evidence_status=evidence_status,
        critical_path_status=cp_status,
        critical_path_reason=cp_reason,
        observed_elapsed_seconds=observed_elapsed,
        execution_critical_path_seconds=execution_cp,
        critical_path_delay_seconds=cp_delay,
        observed_critical_path=observed_path,
        execution_critical_path=execution_path,
        timed_job_count=len(timed_jobs),
        skipped_job_count=len(skipped_jobs),
        untimed_job_count=len(untimed_jobs),
        prior_attempt_job_count=sum(
            1 for job in report.billing_jobs
            if job.source_run_id is None and job.run_attempt != report.provenance.run_attempt
        ),
        linked_worker_job_count=sum(1 for job in report.billing_jobs if job.source_run_id is not None),
        summed_job_wall_seconds=overlap.summed_job_wall_seconds,
        active_union_wall_seconds=overlap.active_union_wall_seconds,
        span_wall_seconds=overlap.span_wall_seconds,
        job_overlap_seconds=overlap.job_overlap_seconds,
        effective_concurrency=overlap.effective_concurrency,
        jobs=job_diags,
        shard_pools=all_pools,
        findings=findings,
        missing_evidence=list(dict.fromkeys(missing)),
    )
