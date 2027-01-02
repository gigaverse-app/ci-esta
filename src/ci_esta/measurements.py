"""Versioned execution facts shared by producers and the report collector."""

from __future__ import annotations

import os
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import AliasPath, BaseModel, ConfigDict, Field, model_validator

from ci_esta.timing import span_seconds

SHARD_EVIDENCE_ENV = "CI_ESTA_SHARD_EVIDENCE_PATH"
OPERATION_MARKER_PREFIX = "[ci-esta-op] "


class WorkloadActivity(StrEnum):
    """Explicitly observed runner activity, distinct from workflow/job phase."""

    PYTEST = "pytest"
    DEPENDENCY_SETUP = "dependency_setup"
    CACHE_OPERATION = "cache_operation"
    SHARD_PROCESSES = "shard_processes"


class _EventHead(BaseModel):
    head_sha: str = Field(default="", validation_alias=AliasPath("pull_request", "head", "sha"))


class MeasurementIdentity(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    run_id: int = Field(ge=0)
    run_attempt: int = Field(ge=1)
    head_sha: str = Field(pattern=r"^(?:[0-9a-f]{40})?$")

    @classmethod
    def from_environment(cls, *, required: bool = False) -> Self:
        event_path = os.environ.get("GITHUB_EVENT_PATH")
        event = _EventHead.model_validate_json(Path(event_path).read_text(encoding="utf-8")) if event_path else _EventHead()
        if required and not all(os.environ.get(key) for key in ("GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_SHA")):
            raise ValueError("GitHub run identity is required")
        return cls(run_id=int(os.environ.get("GITHUB_RUN_ID", "0")),
                   run_attempt=int(os.environ.get("GITHUB_RUN_ATTEMPT", "1")),
                   head_sha=event.head_sha or os.environ.get("GITHUB_SHA", ""))


class _ExecutionScope(MeasurementIdentity):
    """Optional direct execution-scope identity for associating artifacts without job-name guessing."""

    runner_name: str | None = Field(default=None, min_length=1, max_length=256)
    started_at: datetime | None = None
    completed_at: datetime | None = None

    @model_validator(mode="after")
    def ordered_timestamps(self) -> Self:
        # INVARIANT: every recorded operation timestamp is timezone-aware and non-decreasing.
        for label, value in (("started_at", self.started_at), ("completed_at", self.completed_at)):
            if value is not None and value.tzinfo is None:
                raise ValueError(f"{label} must be timezone-aware")
        if self.started_at is not None and self.completed_at is not None and self.completed_at < self.started_at:
            raise ValueError("completed_at precedes started_at")
        return self


class ShardPytestProof(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    activity: Literal[WorkloadActivity.PYTEST]
    session_seconds: float = Field(ge=0)
    exit_code: int


class ShardInterval(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    index: int = Field(ge=1)
    start_seconds: float = Field(ge=0)
    end_seconds: float = Field(ge=0)
    exit_code: int
    #: Observed pytest session duration inside this shard when pytest provenance ran; separate from process wall.
    pytest_seconds: float | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def ordered(self) -> ShardInterval:
        if self.end_seconds < self.start_seconds:
            raise ValueError("shard end precedes start")
        return self

    @property
    def seconds(self) -> float:
        return self.end_seconds - self.start_seconds


class ShardPoolMeasurement(_ExecutionScope):
    schema_version: Literal["ci-esta/shards/v1"] = "ci-esta/shards/v1"
    pool: str = Field(min_length=1, max_length=200)
    job: str | None = Field(default=None, min_length=1, max_length=200)
    activity: WorkloadActivity | None = None
    configured_shards: int = Field(ge=1)
    cpu_count: int | None = Field(default=None, ge=1)
    shards: list[ShardInterval] = Field(min_length=1)

    @model_validator(mode="after")
    def unique_indices(self) -> ShardPoolMeasurement:
        indices = [shard.index for shard in self.shards]
        if len(set(indices)) != len(indices) or max(indices) > self.configured_shards:
            raise ValueError("duplicate or out-of-range shard indices")
        if self.activity is not None and self.activity not in {WorkloadActivity.PYTEST, WorkloadActivity.SHARD_PROCESSES}:
            raise ValueError("shard pool activity must be pytest or shard_processes")
        return self

    @property
    def wall_seconds(self) -> float:
        value = span_seconds((shard.start_seconds for shard in self.shards), (shard.end_seconds for shard in self.shards))
        assert value is not None, "validated shard intervals must have a wall span"
        return value

    @property
    def active_seconds(self) -> float:
        return sum(shard.seconds for shard in self.shards)

    @property
    def capacity_seconds(self) -> float:
        return len(self.shards) * self.wall_seconds


class ReusedLane(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    lane: str = Field(min_length=1, max_length=200)
    job: str = Field(min_length=1, max_length=500)
    source_run_id: int = Field(ge=1)
    source_attempt: int = Field(ge=1)
    source_head_sha: str = Field(pattern=r"^[0-9a-f]{40}$")
    source_job_id: int = Field(ge=1)
    source_seconds: float | None = Field(default=None, ge=0)
    receipt: str | None = Field(default=None, min_length=1, max_length=1000)


class ReuseMeasurement(MeasurementIdentity):
    schema_version: Literal["ci-esta/reuse/v1"] = "ci-esta/reuse/v1"
    receipt: str = Field(min_length=1, max_length=1000)
    execution_context: str = Field(default="", max_length=4000)
    lanes: list[ReusedLane] = Field(default_factory=list)


CacheSource = Literal["host", "peer", "r2", "lookup", "none"]


class _OperationScope(_ExecutionScope):
    job: str | None = Field(default=None, min_length=1, max_length=200)
    scope: str | None = Field(default=None, min_length=1, max_length=1000)
    activity: WorkloadActivity | None = None
    producer: str | None = Field(default=None, min_length=1, max_length=100)


class _ScopedMeasurement(_OperationScope):
    """Identity emitted by record_measurement.py for each job and scope."""

    job: str = Field(min_length=1, max_length=200)
    scope: str = Field(min_length=1, max_length=1000)


class _CacheIdentity(_ScopedMeasurement):
    cache_source: CacheSource | None = None
    cache_size_bytes: int | None = Field(default=None, ge=0)
    cache_matched_scope: str | None = Field(default=None, max_length=500)


class CacheMeasurement(_CacheIdentity):
    schema_version: Literal["ci-esta/cache/v1"] = "ci-esta/cache/v1"
    outcome: Literal["hit", "miss", "repaired", "disabled", "unavailable"]
    sync_seconds: float = Field(ge=0)


class ImageReuseMeasurement(_ScopedMeasurement):
    schema_version: Literal["ci-esta/image/v1"] = "ci-esta/image/v1"
    digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class CacheOperationMeasurement(_CacheIdentity):
    schema_version: Literal["ci-esta/cache-operation/v1"] = "ci-esta/cache-operation/v1"
    cache_kind: Literal["download", "build", "tool"]
    outcome: Literal["exact-hit", "fallback-hit", "miss", "skipped", "unavailable"]
    restore_step: str = Field(default="", max_length=500)
    save_step: str = Field(default="", max_length=500)
    restore_seconds: float | None = Field(default=None, ge=0)
    save_seconds: float | None = Field(default=None, ge=0)
    sync_seconds: float | None = Field(default=None, ge=0)
    sync_outcome: Literal["success", "failure", "cancelled", "skipped"] | None = None


class OperationMarker(_OperationScope):
    """Validated single-line marker emitted to job logs by CI-esta producers."""

    schema_version: Literal["ci-esta/op/v1"] = "ci-esta/op/v1"
    activity: WorkloadActivity
    producer: str = Field(min_length=1, max_length=100)
    started_at: datetime
    completed_at: datetime
    duration_seconds: float | None = Field(default=None, ge=0)
    pytest_seconds: float | None = Field(default=None, ge=0)
    outcome: str | None = Field(default=None, min_length=1, max_length=64)


def format_operation_marker(marker: OperationMarker) -> str:
    return f"{OPERATION_MARKER_PREFIX}{marker.model_dump_json(exclude_none=True)}"


ExecutionMeasurement = Annotated[
    ReuseMeasurement | ShardPoolMeasurement | CacheMeasurement | ImageReuseMeasurement | CacheOperationMeasurement,
    Field(discriminator="schema_version"),
]
