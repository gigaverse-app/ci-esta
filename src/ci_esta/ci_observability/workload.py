"""Interpret explicit execution facts into scoped workload evidence.

Generalize facts, specialize workload interpretation, generalize presentation:
- Activity is separate from job/workflow phase.
- Evidence stays at its narrowest proven scope (step -> job -> run) and never guesses by regex.
- Shard pool wall is never conflated with tests-only wall, and job CPU is never pro-rated to substeps.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime, timezone
from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from ci_esta.ci_observability.enrichment.profiles import pytest_timings
from ci_esta.ci_observability.models import CiObservabilityReportV1, ObservedJobV1, ObservedStepV1
from ci_esta.measurements import (
    OPERATION_MARKER_PREFIX,
    CacheMeasurement,
    CacheOperationMeasurement,
    MeasurementIdentity,
    OperationMarker,
    ShardPoolMeasurement,
    WorkloadActivity,
)
from ci_esta.timing import elapsed_seconds

_LOG_MARKER_LINE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T[\d:.]+Z) " + re.escape(OPERATION_MARKER_PREFIX) + r"(\{.*\})\r?$",
    re.MULTILINE,
)

MARKER_EXTENSION = "ci-esta.operation-markers"
JobMarkers = dict[int, list[tuple[datetime, OperationMarker]]]
_MARKER_ADAPTER = TypeAdapter(dict[int, list[tuple[AwareDatetime, OperationMarker]]])

_MarkerKey = tuple[int, int, WorkloadActivity, str, str | None, datetime, datetime]
_TimedWindow = tuple[float, float]
_StepEntry = tuple["WorkloadOperation", _TimedWindow | None]


class EvidenceScope(StrEnum):
    STEP = "step"
    JOB = "job"
    RUN = "run"


class EvidenceSource(StrEnum):
    JOB_LOG_MARKER = "job_log_marker"
    SHARD_MEASUREMENT = "shard_measurement"
    CACHE_MEASUREMENT = "cache_measurement"
    CACHE_OPERATION_MEASUREMENT = "cache_operation_measurement"
    PYTEST_TIMINGS = "pytest_timings"


class WorkloadOperation(BaseModel):
    """One directly evidenced workload observation at its narrowest proven scope."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    activity: WorkloadActivity
    scope: EvidenceScope
    source: EvidenceSource
    producer: str = Field(min_length=1, max_length=100)
    run_attempt: int = Field(ge=1)
    job_id: int | None = None
    job_name: str | None = None
    step_number: int | None = None
    #: Original GitHub step name when step-scoped; never rewritten.
    step_name: str | None = None
    #: Measured operation wall time (never pro-rated job CPU or substituted step wall).
    duration_seconds: float | None = Field(default=None, ge=0)
    #: Outer child-process wall time of a shard pool; distinct from tests-only wall.
    shard_wall_seconds: float | None = Field(default=None, ge=0)
    shard_active_seconds: float | None = Field(default=None, ge=0)
    shard_capacity_seconds: float | None = Field(default=None, ge=0)
    shard_count: int | None = Field(default=None, ge=1)
    configured_shards: int | None = Field(default=None, ge=1)
    #: Sum of per-shard pytest session durations when every shard emitted pytest provenance.
    pytest_session_seconds: float | None = Field(default=None, ge=0)
    #: Pytest-only wall (standalone pytest session or JUnit slowest shard; never shard pool wall).
    pytest_wall_seconds: float | None = Field(default=None, ge=0)
    pytest_total_test_seconds: float | None = Field(default=None, ge=0)
    sync_seconds: float | None = Field(default=None, ge=0)
    restore_seconds: float | None = Field(default=None, ge=0)
    save_seconds: float | None = Field(default=None, ge=0)
    outcome: str | None = None
    detail: str | None = None


class StepWorkload(BaseModel):
    """Interpreted workload evidence for one GitHub step, preserving its original name."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    step_number: int
    step_name: str
    wall_seconds: float | None = Field(default=None, ge=0)
    activities: tuple[WorkloadActivity, ...] = ()
    operations: list[WorkloadOperation] = Field(default_factory=list)
    #: True when more than one distinct activity was observed inside this step.
    mixed: bool = False
    #: Measured operation time covered within this step (None when no operation had duration).
    covered_seconds: float | None = Field(default=None, ge=0)
    #: Step wall time not accounted for by observed operations (None when wall or coverage is unknown).
    unattributed_seconds: float | None = Field(default=None, ge=0)

    @property
    def activity(self) -> WorkloadActivity | None:
        """Single proven activity for this step, or None when absent or mixed."""
        return self.activities[0] if len(self.activities) == 1 and not self.mixed else None


class JobWorkload(BaseModel):
    """Interpreted workload evidence for one observed job (exact job_id and run_attempt)."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    job_id: int
    job_name: str
    run_attempt: int = Field(ge=1)
    wall_seconds: float | None = Field(default=None, ge=0)
    steps: list[StepWorkload] = Field(default_factory=list)
    #: Evidence bound to this job whose exact step could not be uniquely determined.
    job_scoped_operations: list[WorkloadOperation] = Field(default_factory=list)
    activities: tuple[WorkloadActivity, ...] = ()


class RunWorkloadEvidence(MeasurementIdentity):
    """Scoped workload interpretation for a CI observability report."""

    jobs: dict[int, JobWorkload] = Field(default_factory=dict)
    #: Valid evidence for this run/attempt that could not be uniquely bound to one job.
    run_scoped_operations: list[WorkloadOperation] = Field(default_factory=list)
    activities: tuple[WorkloadActivity, ...] = ()


def _utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc)


def _window_inside(
    outer_start: datetime | None,
    outer_end: datetime | None,
    inner_start: datetime,
    inner_end: datetime,
    *,
    logged_at: datetime | None = None,
) -> bool:
    """True when [inner_start, inner_end] fits inside GitHub's 1-second truncated [outer_start, outer_end]."""
    if outer_start is None or outer_end is None:
        return False
    low = _utc(outer_start).timestamp()
    high = _utc(outer_end).timestamp() + 1.0
    start_ts = _utc(inner_start).timestamp()
    end_ts = _utc(inner_end).timestamp()
    if not (low <= start_ts <= end_ts < high):
        return False
    if logged_at is not None and not (low <= _utc(logged_at).timestamp() < high):
        return False
    return True


def _match_step_by_window(
    job: ObservedJobV1,
    started_at: datetime | None,
    completed_at: datetime | None,
    *,
    logged_at: datetime | None = None,
) -> ObservedStepV1 | None:
    if started_at is None or completed_at is None:
        return None
    matches = [
        step
        for step in job.steps
        if step.conclusion != "skipped"
        and _window_inside(step.started_at, step.completed_at, started_at, completed_at, logged_at=logged_at)
    ]
    # INVARIANT: never guess a step when zero or multiple steps overlap the timestamp window.
    return matches[0] if len(matches) == 1 else None


def _match_step_by_exact_name(job: ObservedJobV1, name: str) -> ObservedStepV1 | None:
    if not name:
        return None
    matches = [
        step
        for step in job.steps
        if step.name == name and step.status == "completed" and step.conclusion != "skipped"
    ]
    return matches[0] if len(matches) == 1 else None


def match_job_for_artifact(
    jobs: list[ObservedJobV1],
    report_run_id: int,
    *,
    run_id: int,
    run_attempt: int,
    runner_name: str | None,
    job_name: str | None,
    started_at: datetime | None,
    completed_at: datetime | None,
) -> ObservedJobV1 | None:
    same_attempt = [
        job
        for job in jobs
        if job.conclusion != "skipped"
        and job.run_attempt == run_attempt
        and (job.source_run_id if job.source_run_id is not None else report_run_id) == run_id
    ]
    if runner_name is not None:
        # INVARIANT: explicit runner_name is authoritative; never fall back to a weaker name match.
        candidates = [job for job in same_attempt if job.runner_name == runner_name]
    elif job_name is not None:
        candidates = [job for job in same_attempt if job.name == job_name]
    else:
        return None
    if started_at is not None and completed_at is not None and candidates:
        candidates = [
            job for job in candidates if _window_inside(job.started_at, job.completed_at, started_at, completed_at)
        ]
    return candidates[0] if len(candidates) == 1 else None


def shard_pool_jobs(pool: ShardPoolMeasurement, report: CiObservabilityReportV1) -> list[ObservedJobV1]:
    """Resolve scoped producers first. Legacy pool names are valid only inside their own run."""
    source = report.provenance
    if pool.head_sha != source.head_sha:
        return []
    if pool.runner_name or pool.job or pool.started_at or pool.completed_at:
        job = match_job_for_artifact(
            report.latest_attempt_jobs, source.run_id, run_id=pool.run_id, run_attempt=pool.run_attempt,
            runner_name=pool.runner_name, job_name=pool.job,
            started_at=pool.started_at, completed_at=pool.completed_at,
        )
        return [job] if job is not None else []
    candidates = [
        job for job in report.latest_attempt_jobs
        if (job.source_run_id or source.run_id) == pool.run_id and job.run_attempt == pool.run_attempt
        and job.conclusion != "skipped"
    ]
    prefix, _, suffix = pool.pool.partition(":")
    for key in (pool.pool, f"{prefix} ({suffix})", prefix):
        if matches := [job for job in candidates if job.name == key]:
            return matches
    # The workflow key can differ in case from its displayed job. A matrix
    # family sharing the key is ambiguous even when one entry has no suffix.
    family = [job for job in candidates if job.name.casefold().split(" (", 1)[0] == prefix.casefold()]
    return family if len(family) == 1 and family[0].name.casefold() == prefix.casefold() else []


def parse_operation_markers(log: str) -> list[tuple[datetime, OperationMarker]]:
    """Parse validated [ci-esta-op] markers from an already-read GitHub Actions job log."""
    if OPERATION_MARKER_PREFIX not in log:
        return []
    parsed: list[tuple[datetime, OperationMarker]] = []
    for match in _LOG_MARKER_LINE.finditer(log):
        try:
            logged_at = _utc(datetime.fromisoformat(match.group(1).replace("Z", "+00:00")))
            marker = OperationMarker.model_validate_json(match.group(2))
        except (ValueError, ValidationError):
            continue
        parsed.append((logged_at, marker))
        if len(parsed) > 64:
            # Do not persist unbounded log output or draw conclusions from a truncated set.
            return []
    return parsed


def with_operation_markers(report: CiObservabilityReportV1, markers: JobMarkers) -> CiObservabilityReportV1:
    """Persist only structured markers from logs already read for CPU measurements."""
    if not markers:
        return report
    extra = _MARKER_ADAPTER.dump_python(markers, mode="json", exclude_none=True)
    return report.model_copy(update={"extensions": {**report.extensions, MARKER_EXTENSION: extra}})


def _report_markers(report: CiObservabilityReportV1, job_logs: Mapping[int, str] | None) -> JobMarkers:
    if job_logs is not None:
        return {job_id: parse_operation_markers(log) for job_id, log in job_logs.items()}
    try:
        return _MARKER_ADAPTER.validate_python(report.extensions.get(MARKER_EXTENSION, {}))
    except ValidationError:
        return {}


def _marker_dedup_key(
    *,
    run_id: int,
    run_attempt: int,
    activity: WorkloadActivity,
    producer: str,
    scope: str | None,
    started_at: datetime | None,
    completed_at: datetime | None,
) -> _MarkerKey | None:
    if started_at is None or completed_at is None:
        return None
    return (run_id, run_attempt, activity, producer, scope, _utc(started_at), _utc(completed_at))


def _cache_operation_activity(item: CacheOperationMeasurement) -> WorkloadActivity:
    if item.activity is not None:
        return item.activity
    # Legacy v1 setup-cached-bun records always include sync_outcome; report-cache never does.
    if item.cache_kind == "download" and item.sync_outcome is not None:
        return WorkloadActivity.DEPENDENCY_SETUP
    return WorkloadActivity.CACHE_OPERATION


def _merged_span_seconds(windows: list[_TimedWindow]) -> float:
    ordered = sorted(windows)
    total = 0.0
    current_start, current_end = ordered[0]
    for start, end in ordered[1:]:
        if start <= current_end:
            current_end = max(current_end, end)
        else:
            total += current_end - current_start
            current_start, current_end = start, end
    return total + (current_end - current_start)


def _step_coverage(step: ObservedStepV1, entries: list[_StepEntry]) -> tuple[float | None, float | None]:
    windows = [window for _, window in entries if window is not None]
    if windows and len(windows) == len(entries):
        covered = _merged_span_seconds(windows)
    else:
        durations = [op.duration_seconds for op, _ in entries if op.duration_seconds is not None]
        if not durations:
            return None, None
        covered = sum(durations)
    covered_rounded = round(covered, 1)
    if step.wall_seconds is None:
        return covered_rounded, None
    return covered_rounded, round(max(0.0, step.wall_seconds - covered), 1)


def _window_pair(started_at: datetime | None, completed_at: datetime | None) -> _TimedWindow | None:
    if started_at is None or completed_at is None:
        return None
    return (_utc(started_at).timestamp(), _utc(completed_at).timestamp())


def _sort_activities(activities: set[WorkloadActivity]) -> tuple[WorkloadActivity, ...]:
    return tuple(sorted(activities, key=lambda item: item.value))


def _scope_for(job: ObservedJobV1 | None, step: ObservedStepV1 | None) -> EvidenceScope:
    if step is not None:
        return EvidenceScope.STEP
    return EvidenceScope.JOB if job is not None else EvidenceScope.RUN


class _ValidatedMarkerIndex:
    """Validated job-log markers indexed for deduplication with measurement artifacts."""

    def __init__(self, entries: list[tuple[ObservedJobV1, ObservedStepV1 | None, OperationMarker]]) -> None:
        self.entries = entries
        self._consumed: set[int] = set()
        self._by_key: dict[_MarkerKey, list[int]] = {}
        for idx, (_, _, marker) in enumerate(entries):
            key = _marker_dedup_key(
                run_id=marker.run_id,
                run_attempt=marker.run_attempt,
                activity=marker.activity,
                producer=marker.producer,
                scope=marker.scope,
                started_at=marker.started_at,
                completed_at=marker.completed_at,
            )
            if key is not None:
                self._by_key.setdefault(key, []).append(idx)

    def claim(
        self,
        *,
        run_id: int,
        run_attempt: int,
        activity: WorkloadActivity,
        producer: str,
        scope: str | None,
        started_at: datetime | None,
        completed_at: datetime | None,
        runner_name: str | None,
    ) -> tuple[ObservedJobV1, ObservedStepV1 | None] | None:
        key = _marker_dedup_key(
            run_id=run_id,
            run_attempt=run_attempt,
            activity=activity,
            producer=producer,
            scope=scope,
            started_at=started_at,
            completed_at=completed_at,
        )
        if key is None:
            return None
        matches = [idx for idx in self._by_key.get(key, ()) if idx not in self._consumed]
        if len(matches) != 1:
            return None
        job, step, _ = self.entries[matches[0]]
        if runner_name is not None and job.runner_name != runner_name:
            return None
        self._consumed.add(matches[0])
        return job, step

    def unconsumed(self) -> list[tuple[ObservedJobV1, ObservedStepV1 | None, OperationMarker]]:
        return [entry for idx, entry in enumerate(self.entries) if idx not in self._consumed]


def _validate_log_markers(
    target_jobs: list[ObservedJobV1],
    report_run_id: int,
    head_sha: str,
    job_markers: JobMarkers,
) -> _ValidatedMarkerIndex:
    entries: list[tuple[ObservedJobV1, ObservedStepV1 | None, OperationMarker]] = []
    if not job_markers:
        return _ValidatedMarkerIndex(entries)
    for job in target_jobs:
        records = job_markers.get(job.job_id)
        if not records or job.conclusion == "skipped":
            continue
        expected_run_id = job.source_run_id if job.source_run_id is not None else report_run_id
        for logged_at, marker in records:
            # INVARIANT: log markers must match the exact job's run, attempt, head SHA, runner and time span.
            if (marker.run_id, marker.run_attempt, marker.head_sha) != (expected_run_id, job.run_attempt, head_sha):
                continue
            if marker.runner_name is not None and job.runner_name is not None and marker.runner_name != job.runner_name:
                continue
            if job.started_at is not None and job.completed_at is not None and not _window_inside(
                job.started_at, job.completed_at, marker.started_at, marker.completed_at, logged_at=logged_at
            ):
                continue
            step = _match_step_by_window(job, marker.started_at, marker.completed_at, logged_at=logged_at)
            entries.append((job, step, marker))
    return _ValidatedMarkerIndex(entries)


def _resolve_artifact_target(
    markers: _ValidatedMarkerIndex,
    target_jobs: list[ObservedJobV1],
    report_run_id: int,
    *,
    run_id: int,
    run_attempt: int,
    activity: WorkloadActivity,
    producer: str,
    scope: str | None,
    runner_name: str | None,
    job_name: str | None,
    started_at: datetime | None,
    completed_at: datetime | None,
) -> tuple[ObservedJobV1 | None, ObservedStepV1 | None]:
    claimed = markers.claim(
        runner_name=runner_name,
        run_id=run_id,
        run_attempt=run_attempt,
        activity=activity,
        producer=producer,
        scope=scope,
        started_at=started_at,
        completed_at=completed_at,
    )
    if claimed is not None:
        return claimed
    job = match_job_for_artifact(
        target_jobs,
        report_run_id,
        run_id=run_id,
        run_attempt=run_attempt,
        runner_name=runner_name,
        job_name=job_name,
        started_at=started_at,
        completed_at=completed_at,
    )
    step = _match_step_by_window(job, started_at, completed_at) if job is not None else None
    return job, step


def _interpret_shard_pool(
    item: ShardPoolMeasurement,
    markers: _ValidatedMarkerIndex,
    target_jobs: list[ObservedJobV1],
    report_run_id: int,
) -> tuple[WorkloadOperation, _TimedWindow | None]:
    # INVARIANT: a shard pool proves pytest only when explicitly marked pytest; otherwise shard_processes.
    activity = item.activity if item.activity == WorkloadActivity.PYTEST else WorkloadActivity.SHARD_PROCESSES
    job, step = _resolve_artifact_target(
        markers,
        target_jobs,
        report_run_id,
        run_id=item.run_id,
        run_attempt=item.run_attempt,
        activity=activity,
        producer="run-local",
        scope=item.pool,
        runner_name=item.runner_name,
        job_name=item.job,
        started_at=item.started_at,
        completed_at=item.completed_at,
    )
    all_pytest = all(shard.pytest_seconds is not None for shard in item.shards)
    pytest_session = (
        round(sum(shard.pytest_seconds for shard in item.shards if shard.pytest_seconds is not None), 6)
        if all_pytest
        else None
    )
    op = WorkloadOperation(
        activity=activity,
        scope=_scope_for(job, step),
        source=EvidenceSource.SHARD_MEASUREMENT,
        producer="run-local",
        run_attempt=item.run_attempt,
        job_id=job.job_id if job is not None else None,
        job_name=job.name if job is not None else None,
        step_number=step.number if step is not None else None,
        step_name=step.name if step is not None else None,
        duration_seconds=round(item.wall_seconds, 6),
        shard_wall_seconds=round(item.wall_seconds, 6),
        shard_active_seconds=round(item.active_seconds, 6),
        shard_capacity_seconds=round(item.capacity_seconds, 6),
        shard_count=len(item.shards),
        configured_shards=item.configured_shards,
        pytest_session_seconds=pytest_session,
        outcome="passed" if all(shard.exit_code == 0 for shard in item.shards) else "failed",
        detail=item.pool,
    )
    return op, _window_pair(item.started_at, item.completed_at)


def _interpret_cache(
    item: CacheMeasurement,
    markers: _ValidatedMarkerIndex,
    target_jobs: list[ObservedJobV1],
    report_run_id: int,
) -> tuple[WorkloadOperation, _TimedWindow | None]:
    activity = item.activity or WorkloadActivity.DEPENDENCY_SETUP
    producer = item.producer or "setup-cached-uv"
    job, step = _resolve_artifact_target(
        markers,
        target_jobs,
        report_run_id,
        run_id=item.run_id,
        run_attempt=item.run_attempt,
        activity=activity,
        producer=producer,
        scope=item.scope,
        runner_name=item.runner_name,
        job_name=item.job,
        started_at=item.started_at,
        completed_at=item.completed_at,
    )
    op = WorkloadOperation(
        activity=activity,
        scope=_scope_for(job, step),
        source=EvidenceSource.CACHE_MEASUREMENT,
        producer=producer,
        run_attempt=item.run_attempt,
        job_id=job.job_id if job is not None else None,
        job_name=job.name if job is not None else None,
        step_number=step.number if step is not None else None,
        step_name=step.name if step is not None else None,
        duration_seconds=elapsed_seconds(item.started_at, item.completed_at),
        sync_seconds=round(item.sync_seconds, 6),
        outcome=item.outcome,
        detail=item.scope,
    )
    return op, _window_pair(item.started_at, item.completed_at)


def _interpret_cache_operation(
    item: CacheOperationMeasurement,
    markers: _ValidatedMarkerIndex,
    target_jobs: list[ObservedJobV1],
    report_run_id: int,
) -> list[_StepEntry]:
    activity = _cache_operation_activity(item)
    producer = item.producer or (
        "setup-cached-bun" if activity == WorkloadActivity.DEPENDENCY_SETUP else "report-cache"
    )
    job, step = _resolve_artifact_target(
        markers,
        target_jobs,
        report_run_id,
        run_id=item.run_id,
        run_attempt=item.run_attempt,
        activity=activity,
        producer=producer,
        scope=item.scope,
        runner_name=item.runner_name,
        job_name=item.job,
        started_at=item.started_at,
        completed_at=item.completed_at,
    )
    if job is not None and step is None and (item.restore_step or item.save_step):
        restore_match = _match_step_by_exact_name(job, item.restore_step)
        save_match = _match_step_by_exact_name(job, item.save_step)
        explicit: list[tuple[ObservedStepV1, float | None, float | None, float | None]] = []
        if restore_match is not None and save_match is not None and restore_match.number == save_match.number:
            explicit.append((restore_match, item.restore_seconds, item.save_seconds, restore_match.wall_seconds))
        else:
            if restore_match is not None:
                dur = item.restore_seconds if item.restore_seconds is not None else restore_match.wall_seconds
                explicit.append((restore_match, dur, None, dur))
            if save_match is not None:
                dur = item.save_seconds if item.save_seconds is not None else save_match.wall_seconds
                explicit.append((save_match, None, dur, dur))
        if explicit:
            return [
                (
                    WorkloadOperation(
                        activity=activity,
                        scope=EvidenceScope.STEP,
                        source=EvidenceSource.CACHE_OPERATION_MEASUREMENT,
                        producer=producer,
                        run_attempt=item.run_attempt,
                        job_id=job.job_id,
                        job_name=job.name,
                        step_number=matched_step.number,
                        step_name=matched_step.name,
                        duration_seconds=round(dur, 6) if dur is not None else None,
                        restore_seconds=round(restore_sec, 6) if restore_sec is not None else None,
                        save_seconds=round(save_sec, 6) if save_sec is not None else None,
                        outcome=item.outcome,
                        detail=item.scope,
                    ),
                    None,
                )
                for matched_step, restore_sec, save_sec, dur in explicit
            ]
    op = WorkloadOperation(
        activity=activity,
        scope=_scope_for(job, step),
        source=EvidenceSource.CACHE_OPERATION_MEASUREMENT,
        producer=producer,
        run_attempt=item.run_attempt,
        job_id=job.job_id if job is not None else None,
        job_name=job.name if job is not None else None,
        step_number=step.number if step is not None else None,
        step_name=step.name if step is not None else None,
        duration_seconds=elapsed_seconds(item.started_at, item.completed_at),
        restore_seconds=round(item.restore_seconds, 6) if item.restore_seconds is not None else None,
        save_seconds=round(item.save_seconds, 6) if item.save_seconds is not None else None,
        sync_seconds=round(item.sync_seconds, 6) if item.sync_seconds is not None else None,
        outcome=item.outcome,
        detail=item.scope,
    )
    return [(op, _window_pair(item.started_at, item.completed_at))]


def _marker_to_operation(
    job: ObservedJobV1,
    step: ObservedStepV1 | None,
    marker: OperationMarker,
) -> _StepEntry:
    duration = (
        marker.duration_seconds
        if marker.duration_seconds is not None
        else elapsed_seconds(marker.started_at, marker.completed_at)
    )
    is_pool_marker = marker.producer == "run-local"
    op = WorkloadOperation(
        activity=marker.activity,
        scope=_scope_for(job, step),
        source=EvidenceSource.JOB_LOG_MARKER,
        producer=marker.producer,
        run_attempt=marker.run_attempt,
        job_id=job.job_id,
        job_name=job.name,
        step_number=step.number if step is not None else None,
        step_name=step.name if step is not None else None,
        duration_seconds=round(duration, 6) if duration is not None else None,
        shard_wall_seconds=round(duration, 6) if is_pool_marker and duration is not None else None,
        pytest_wall_seconds=round(marker.pytest_seconds, 6) if marker.pytest_seconds is not None else None,
        outcome=marker.outcome,
        detail=marker.scope,
    )
    return op, _window_pair(marker.started_at, marker.completed_at)


def _record_scoped(
    op: WorkloadOperation,
    window: _TimedWindow | None,
    step_buckets: dict[int, dict[int, list[_StepEntry]]],
    job_buckets: dict[int, list[WorkloadOperation]],
    run_ops: list[WorkloadOperation],
) -> None:
    if op.scope == EvidenceScope.STEP and op.job_id is not None and op.step_number is not None:
        step_buckets.setdefault(op.job_id, {}).setdefault(op.step_number, []).append((op, window))
    elif op.scope == EvidenceScope.JOB and op.job_id is not None:
        job_buckets.setdefault(op.job_id, []).append(op)
    else:
        run_ops.append(op)


def _build_job_workloads(
    target_jobs: list[ObservedJobV1],
    step_buckets: dict[int, dict[int, list[_StepEntry]]],
    job_buckets: dict[int, list[WorkloadOperation]],
) -> tuple[dict[int, JobWorkload], set[WorkloadActivity]]:
    jobs_out: dict[int, JobWorkload] = {}
    all_activities: set[WorkloadActivity] = set()
    for job in target_jobs:
        steps_by_number = {step.number: step for step in job.steps}
        step_models: list[StepWorkload] = []
        job_activities: set[WorkloadActivity] = set()
        for step_number in sorted(step_buckets.get(job.job_id, {})):
            step = steps_by_number[step_number]
            entries = step_buckets[job.job_id][step_number]
            ops = [op for op, _ in entries]
            activities = _sort_activities({op.activity for op in ops})
            covered, unattributed = _step_coverage(step, entries)
            step_models.append(
                StepWorkload(
                    step_number=step.number,
                    step_name=step.name,
                    wall_seconds=step.wall_seconds,
                    activities=activities,
                    operations=ops,
                    mixed=len(activities) > 1,
                    covered_seconds=covered,
                    unattributed_seconds=unattributed,
                )
            )
            job_activities.update(activities)
        job_only = job_buckets.get(job.job_id, [])
        job_activities.update(op.activity for op in job_only)
        all_activities.update(job_activities)
        jobs_out[job.job_id] = JobWorkload(
            job_id=job.job_id,
            job_name=job.name,
            run_attempt=job.run_attempt,
            wall_seconds=job.wall_seconds,
            steps=step_models,
            job_scoped_operations=job_only,
            activities=_sort_activities(job_activities),
        )
    return jobs_out, all_activities


def interpret_workloads(
    report: CiObservabilityReportV1,
    *,
    job_logs: Mapping[int, str] | None = None,
    include_all_attempts: bool = False,
) -> RunWorkloadEvidence:
    """Interpret explicit measurement artifacts, already-read job logs and test timings.

    Makes no network calls. Preserves unknown attribution at the narrowest known scope.
    """
    source = report.provenance
    target_jobs = list(report.billing_jobs if include_all_attempts else report.latest_attempt_jobs)
    markers = _validate_log_markers(target_jobs, source.run_id, source.head_sha, _report_markers(report, job_logs))
    step_buckets: dict[int, dict[int, list[_StepEntry]]] = {}
    job_buckets: dict[int, list[WorkloadOperation]] = {}
    run_ops: list[WorkloadOperation] = []

    target_run_attempts = {
        (job.source_run_id if job.source_run_id is not None else source.run_id, job.run_attempt)
        for job in target_jobs
    }
    for item in report.measurements:
        if item.head_sha != source.head_sha:
            continue
        if item.run_id == source.run_id:
            if not include_all_attempts and item.run_attempt != source.run_attempt:
                continue
        elif (item.run_id, item.run_attempt) not in target_run_attempts:
            continue
        if isinstance(item, ShardPoolMeasurement):
            op, window = _interpret_shard_pool(item, markers, target_jobs, source.run_id)
            _record_scoped(op, window, step_buckets, job_buckets, run_ops)
        elif isinstance(item, CacheMeasurement):
            op, window = _interpret_cache(item, markers, target_jobs, source.run_id)
            _record_scoped(op, window, step_buckets, job_buckets, run_ops)
        elif isinstance(item, CacheOperationMeasurement):
            for op, window in _interpret_cache_operation(item, markers, target_jobs, source.run_id):
                _record_scoped(op, window, step_buckets, job_buckets, run_ops)

    for job, step, marker in markers.unconsumed():
        op, window = _marker_to_operation(job, step, marker)
        _record_scoped(op, window, step_buckets, job_buckets, run_ops)

    timings = pytest_timings(report.extensions)
    if timings is None and report.test_selection is not None and not isinstance(report.test_selection, dict):
        timings = report.test_selection.pytest
    if timings is not None:
        run_ops.append(
            WorkloadOperation(
                activity=WorkloadActivity.PYTEST,
                scope=EvidenceScope.RUN,
                source=EvidenceSource.PYTEST_TIMINGS,
                producer="pytest-timings",
                run_attempt=source.run_attempt,
                shard_count=timings.shard_count,
                pytest_wall_seconds=round(timings.wall_seconds, 6) if timings.wall_seconds is not None else None,
                pytest_total_test_seconds=(
                    round(timings.total_test_seconds, 6) if timings.total_test_seconds is not None else None
                ),
            )
        )

    jobs_out, job_activities = _build_job_workloads(target_jobs, step_buckets, job_buckets)
    all_activities = job_activities | {op.activity for op in run_ops}
    return RunWorkloadEvidence(
        run_id=source.run_id,
        run_attempt=source.run_attempt,
        head_sha=source.head_sha,
        jobs=jobs_out,
        run_scoped_operations=run_ops,
        activities=_sort_activities(all_activities),
    )


def workload_jobs(report: CiObservabilityReportV1) -> dict[int, JobWorkload]:
    """Keep partial reports useful when their provenance cannot identify a workload."""
    try:
        return interpret_workloads(report).jobs
    except ValidationError:
        return {}
