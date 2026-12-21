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

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from ci_esta.ci_observability.enrichment.profiles import pytest_timings
from ci_esta.ci_observability.models import CiObservabilityReportV1, ObservedJobV1, ObservedStepV1
from ci_esta.measurements import (
    OPERATION_MARKER_PREFIX,
    CacheMeasurement,
    CacheOperationMeasurement,
    OperationMarker,
    ShardPoolMeasurement,
    WorkloadActivity,
)

_LOG_MARKER_LINE = re.compile(
    r"^(\d{4}-\d{2}-\d{2}T[\d:.]+Z) " + re.escape(OPERATION_MARKER_PREFIX) + r"(\{.*\})\r?$",
    re.MULTILINE,
)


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


class RunWorkloadEvidence(BaseModel):
    """Scoped workload interpretation for a CI observability report."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    run_id: int = Field(ge=0)
    run_attempt: int = Field(ge=1)
    head_sha: str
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
    if logged_at is not None:
        log_ts = _utc(logged_at).timestamp()
        if not (low <= log_ts < high):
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


def _match_job_for_artifact(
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
    if started_at is not None and completed_at is not None and len(candidates) > 0:
        bounded = [
            job for job in candidates if _window_inside(job.started_at, job.completed_at, started_at, completed_at)
        ]
        # Narrow only when timestamps are present on the candidate jobs.
        if any(job.started_at is not None and job.completed_at is not None for job in candidates):
            candidates = bounded
    return candidates[0] if len(candidates) == 1 else None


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
    return parsed


def _marker_dedup_key(
    *,
    run_id: int,
    run_attempt: int,
    activity: WorkloadActivity,
    producer: str,
    scope: str | None,
    started_at: datetime | None,
    completed_at: datetime | None,
) -> tuple[int, int, WorkloadActivity, str, str | None, datetime, datetime] | None:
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


def _merged_span_seconds(windows: list[tuple[float, float]]) -> float:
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


def _step_coverage(
    step: ObservedStepV1,
    entries: list[tuple[WorkloadOperation, tuple[float, float] | None]],
) -> tuple[float | None, float | None]:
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


def _window_pair(started_at: datetime | None, completed_at: datetime | None) -> tuple[float, float] | None:
    if started_at is None or completed_at is None:
        return None
    return (_utc(started_at).timestamp(), _utc(completed_at).timestamp())


def _elapsed(started_at: datetime | None, completed_at: datetime | None) -> float | None:
    if started_at is None or completed_at is None:
        return None
    return round((_utc(completed_at) - _utc(started_at)).total_seconds(), 6)


def _sort_activities(activities: set[WorkloadActivity]) -> tuple[WorkloadActivity, ...]:
    return tuple(sorted(activities, key=lambda item: item.value))


def _record_scoped(
    op: WorkloadOperation,
    window: tuple[float, float] | None,
    step_buckets: dict[int, dict[int, list[tuple[WorkloadOperation, tuple[float, float] | None]]]],
    job_buckets: dict[int, list[WorkloadOperation]],
    run_ops: list[WorkloadOperation],
) -> None:
    if op.scope == EvidenceScope.STEP and op.job_id is not None and op.step_number is not None:
        step_buckets.setdefault(op.job_id, {}).setdefault(op.step_number, []).append((op, window))
    elif op.scope == EvidenceScope.JOB and op.job_id is not None:
        job_buckets.setdefault(op.job_id, []).append(op)
    else:
        run_ops.append(op)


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
    step_buckets: dict[int, dict[int, list[tuple[WorkloadOperation, tuple[float, float] | None]]]] = {}
    job_buckets: dict[int, list[WorkloadOperation]] = {}
    run_ops: list[WorkloadOperation] = []

    # Step 1: validate markers from already-read logs directly against each job's exact identity.
    validated_markers: list[tuple[ObservedJobV1, ObservedStepV1 | None, OperationMarker]] = []
    marker_index: dict[
        tuple[int, int, WorkloadActivity, str, str | None, datetime, datetime],
        list[int],
    ] = {}
    if job_logs:
        for job in target_jobs:
            log = job_logs.get(job.job_id)
            if not log or job.conclusion == "skipped":
                continue
            expected_run_id = job.source_run_id if job.source_run_id is not None else source.run_id
            for logged_at, marker in parse_operation_markers(log):
                # INVARIANT: log markers must match the exact job's run, attempt, head SHA, runner and time span.
                if (marker.run_id, marker.run_attempt, marker.head_sha) != (
                    expected_run_id,
                    job.run_attempt,
                    source.head_sha,
                ):
                    continue
                if marker.runner_name is not None and job.runner_name is not None and marker.runner_name != job.runner_name:
                    continue
                if (
                    job.started_at is not None
                    and job.completed_at is not None
                    and not _window_inside(
                        job.started_at, job.completed_at, marker.started_at, marker.completed_at, logged_at=logged_at
                    )
                ):
                    continue
                step = _match_step_by_window(job, marker.started_at, marker.completed_at, logged_at=logged_at)
                idx = len(validated_markers)
                validated_markers.append((job, step, marker))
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
                    marker_index.setdefault(key, []).append(idx)

    consumed_markers: set[int] = set()

    def _claim_marker(
        *,
        run_id: int,
        run_attempt: int,
        activity: WorkloadActivity,
        producer: str,
        scope: str | None,
        started_at: datetime | None,
        completed_at: datetime | None,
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
        matches = [idx for idx in marker_index.get(key, ()) if idx not in consumed_markers]
        if len(matches) != 1:
            return None
        consumed_markers.add(matches[0])
        job, step, _ = validated_markers[matches[0]]
        return job, step

    # Step 2: interpret measurement artifacts already collected on the report.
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
            # INVARIANT: a shard pool proves pytest only when explicitly marked pytest; otherwise shard_processes.
            activity = item.activity if item.activity == WorkloadActivity.PYTEST else WorkloadActivity.SHARD_PROCESSES
            claimed = _claim_marker(
                run_id=item.run_id,
                run_attempt=item.run_attempt,
                activity=activity,
                producer="run-local",
                scope=item.pool,
                started_at=item.started_at,
                completed_at=item.completed_at,
            )
            if claimed is not None:
                job, step = claimed
            else:
                job = _match_job_for_artifact(
                    target_jobs,
                    source.run_id,
                    run_id=item.run_id,
                    run_attempt=item.run_attempt,
                    runner_name=item.runner_name,
                    job_name=item.job,
                    started_at=item.started_at,
                    completed_at=item.completed_at,
                )
                step = _match_step_by_window(job, item.started_at, item.completed_at) if job is not None else None
            all_pytest = all(shard.pytest_seconds is not None for shard in item.shards)
            pytest_session = (
                round(sum(shard.pytest_seconds for shard in item.shards if shard.pytest_seconds is not None), 6)
                if all_pytest
                else None
            )
            op = WorkloadOperation(
                activity=activity,
                scope=EvidenceScope.STEP if step is not None else (EvidenceScope.JOB if job is not None else EvidenceScope.RUN),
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
            _record_scoped(op, _window_pair(item.started_at, item.completed_at), step_buckets, job_buckets, run_ops)
        elif isinstance(item, CacheMeasurement):
            activity = item.activity or WorkloadActivity.DEPENDENCY_SETUP
            producer = item.producer or "setup-cached-uv"
            claimed = _claim_marker(
                run_id=item.run_id,
                run_attempt=item.run_attempt,
                activity=activity,
                producer=producer,
                scope=item.scope,
                started_at=item.started_at,
                completed_at=item.completed_at,
            )
            if claimed is not None:
                job, step = claimed
            else:
                job = _match_job_for_artifact(
                    target_jobs,
                    source.run_id,
                    run_id=item.run_id,
                    run_attempt=item.run_attempt,
                    runner_name=item.runner_name,
                    job_name=item.job,
                    started_at=item.started_at,
                    completed_at=item.completed_at,
                )
                step = _match_step_by_window(job, item.started_at, item.completed_at) if job is not None else None
            op = WorkloadOperation(
                activity=activity,
                scope=EvidenceScope.STEP if step is not None else (EvidenceScope.JOB if job is not None else EvidenceScope.RUN),
                source=EvidenceSource.CACHE_MEASUREMENT,
                producer=producer,
                run_attempt=item.run_attempt,
                job_id=job.job_id if job is not None else None,
                job_name=job.name if job is not None else None,
                step_number=step.number if step is not None else None,
                step_name=step.name if step is not None else None,
                duration_seconds=_elapsed(item.started_at, item.completed_at),
                sync_seconds=round(item.sync_seconds, 6),
                outcome=item.outcome,
                detail=item.scope,
            )
            _record_scoped(op, _window_pair(item.started_at, item.completed_at), step_buckets, job_buckets, run_ops)
        elif isinstance(item, CacheOperationMeasurement):
            activity = _cache_operation_activity(item)
            producer = item.producer or ("setup-cached-bun" if activity == WorkloadActivity.DEPENDENCY_SETUP else "report-cache")
            claimed = _claim_marker(
                run_id=item.run_id,
                run_attempt=item.run_attempt,
                activity=activity,
                producer=producer,
                scope=item.scope,
                started_at=item.started_at,
                completed_at=item.completed_at,
            )
            if claimed is not None:
                job, step = claimed
            else:
                job = _match_job_for_artifact(
                    target_jobs,
                    source.run_id,
                    run_id=item.run_id,
                    run_attempt=item.run_attempt,
                    runner_name=item.runner_name,
                    job_name=item.job,
                    started_at=item.started_at,
                    completed_at=item.completed_at,
                )
                step = _match_step_by_window(job, item.started_at, item.completed_at) if job is not None else None
            explicit_steps: list[tuple[ObservedStepV1, float | None, float | None, float | None]] = []
            if job is not None and step is None and (item.restore_step or item.save_step):
                restore_match = _match_step_by_exact_name(job, item.restore_step)
                save_match = _match_step_by_exact_name(job, item.save_step)
                if restore_match is not None and save_match is not None and restore_match.number == save_match.number:
                    explicit_steps.append((restore_match, item.restore_seconds, item.save_seconds, restore_match.wall_seconds))
                else:
                    if restore_match is not None:
                        explicit_steps.append(
                            (restore_match, item.restore_seconds, None, item.restore_seconds if item.restore_seconds is not None else restore_match.wall_seconds)
                        )
                    if save_match is not None:
                        explicit_steps.append(
                            (save_match, None, item.save_seconds, item.save_seconds if item.save_seconds is not None else save_match.wall_seconds)
                        )
            if explicit_steps and job is not None:
                for matched_step, restore_sec, save_sec, dur in explicit_steps:
                    op = WorkloadOperation(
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
                        sync_seconds=round(item.sync_seconds, 6) if item.sync_seconds is not None else None,
                        outcome=item.outcome,
                        detail=item.scope,
                    )
                    _record_scoped(op, None, step_buckets, job_buckets, run_ops)
            else:
                op = WorkloadOperation(
                    activity=activity,
                    scope=EvidenceScope.STEP if step is not None else (EvidenceScope.JOB if job is not None else EvidenceScope.RUN),
                    source=EvidenceSource.CACHE_OPERATION_MEASUREMENT,
                    producer=producer,
                    run_attempt=item.run_attempt,
                    job_id=job.job_id if job is not None else None,
                    job_name=job.name if job is not None else None,
                    step_number=step.number if step is not None else None,
                    step_name=step.name if step is not None else None,
                    duration_seconds=_elapsed(item.started_at, item.completed_at),
                    restore_seconds=round(item.restore_seconds, 6) if item.restore_seconds is not None else None,
                    save_seconds=round(item.save_seconds, 6) if item.save_seconds is not None else None,
                    sync_seconds=round(item.sync_seconds, 6) if item.sync_seconds is not None else None,
                    outcome=item.outcome,
                    detail=item.scope,
                )
                _record_scoped(op, _window_pair(item.started_at, item.completed_at), step_buckets, job_buckets, run_ops)

    # Step 3: emit any validated log markers not already represented by a richer artifact.
    for idx, (job, step, marker) in enumerate(validated_markers):
        if idx in consumed_markers:
            continue
        duration = marker.duration_seconds if marker.duration_seconds is not None else _elapsed(marker.started_at, marker.completed_at)
        is_pool_marker = marker.producer == "run-local"
        op = WorkloadOperation(
            activity=marker.activity,
            scope=EvidenceScope.STEP if step is not None else EvidenceScope.JOB,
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
        _record_scoped(op, _window_pair(marker.started_at, marker.completed_at), step_buckets, job_buckets, run_ops)

    # Step 4: include run-scoped JUnit/aggregated pytest timings without attributing to an arbitrary job.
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

    # Step 5: assemble JobWorkload and RunWorkloadEvidence views.
    jobs_out: dict[int, JobWorkload] = {}
    all_activities: set[WorkloadActivity] = {op.activity for op in run_ops}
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

    return RunWorkloadEvidence(
        run_id=source.run_id,
        run_attempt=source.run_attempt,
        head_sha=source.head_sha,
        jobs=jobs_out,
        run_scoped_operations=run_ops,
        activities=_sort_activities(all_activities),
    )
