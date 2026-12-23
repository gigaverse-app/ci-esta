"""
Versioned data contracts for shared CI observability.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SerializeAsAny,
    computed_field,
    field_validator,
    model_validator,
)

from ci_esta.ci_observability.critical_path import CriticalPathResult
from ci_esta.ci_observability.impact import ImpactResult
from ci_esta.ci_observability.work_selection import WorkSelectionV1
from ci_esta.measurements import ExecutionMeasurement
from ci_esta.timing import elapsed_seconds


class CollectionStatus(StrEnum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"


class TimingStatus(StrEnum):
    COMPLETE = "complete"
    ACCRUED = "accrued"
    NOT_TIMED = "not_timed"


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


class GateKind(StrEnum):
    ACTIONS_JOB = "actions_job"
    COMMIT_STATUS = "commit_status"


class DirectPrerequisiteV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    job_id: str
    result: str
    display_name: str | None = None


class ActionsJobGateSelectorV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[GateKind.ACTIONS_JOB]
    runner_name: str | None = Field(default=None, min_length=1)
    job_name: str | None = Field(default=None, min_length=1)
    display_name: str | None = None
    direct_prerequisites: list[DirectPrerequisiteV1] = Field(default_factory=list)

    @model_validator(mode="after")
    def one_identity(self) -> "ActionsJobGateSelectorV1":
        # Job display names and runner machine names are distinct GitHub API fields.
        if (self.runner_name is None) == (self.job_name is None):
            raise ValueError("Specify exactly one of job_name or runner_name")
        return self


class CommitStatusGateSelectorV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal[GateKind.COMMIT_STATUS]
    context: str
    display_name: str | None = None
    direct_prerequisites: list[DirectPrerequisiteV1] = Field(default_factory=list)


GateSelectorV1 = Annotated[
    ActionsJobGateSelectorV1 | CommitStatusGateSelectorV1,
    Field(discriminator="kind"),
]


class GitHubStepV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    number: int
    name: str
    status: str
    conclusion: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None


class GitHubJobV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    id: int
    name: str
    run_attempt: int = 1
    # A linked worker keeps its native job/attempt identity and the attempt that dispatched it.
    source_run_id: int | None = None
    parent_run_attempt: int | None = None
    status: str
    conclusion: str | None = None
    #: When GitHub queued the job: after the jobs it needs completed.
    created_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    runner_name: str | None = None
    runner_group_name: str | None = None
    labels: list[str] = Field(default_factory=list)
    steps: list[GitHubStepV1] = Field(default_factory=list)

    @property
    def wall_seconds(self) -> float | None:
        return None if self.conclusion == "skipped" else elapsed_seconds(self.started_at, self.completed_at)


class GitHubReferencedWorkflowV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    path: str
    sha: str


class GitHubRunRepositoryV1(BaseModel):
    id: int | None = None
    model_config = ConfigDict(frozen=True, extra="ignore")

    private: bool | None = None


class GitHubRunV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    id: int
    #: The run's GraphQL identity.
    node_id: str | None = None
    name: str
    workflow_id: int | None = None
    run_attempt: int
    event: str | None = None
    status: str
    conclusion: str | None = None
    created_at: datetime
    updated_at: datetime | None = None
    run_started_at: datetime | None = None
    head_branch: str | None = None
    head_sha: str
    path: str | None = None
    display_title: str | None = None
    head_repository: GitHubRunRepositoryV1 | None = None
    referenced_workflows: list[GitHubReferencedWorkflowV1] = Field(default_factory=list)
    repository: GitHubRunRepositoryV1 | None = None
    pull_requests: list["GitHubPullRequestV1"] = Field(default_factory=list)


class GitHubPullRequestV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    number: int


class RunWithoutAttemptV1(GitHubRunV1):
    """A run read through GraphQL, which does not say how often the run was attempted."""

    run_attempt: int | None = None


class GitHubPRRepositoryV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    full_name: str


class GitHubPRRefV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    ref: str
    sha: str
    repo: GitHubPRRepositoryV1 | None


class GitHubPRDetailsV1(GitHubPullRequestV1):
    """Authoritative pull detail, rather than the sparse association on a run."""

    merged_at: datetime | None = None
    merge_commit_sha: str | None = None
    updated_at: datetime
    head: GitHubPRRefV1
    base: GitHubPRRefV1


class GitHubRunJobsV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    run: GitHubRunV1
    jobs: list[GitHubJobV1]


class GitHubCommitStatusV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    context: str
    state: str
    created_at: datetime
    updated_at: datetime


class ObservedStepV1(GitHubStepV1):
    """Step timestamps explain job time; they are never separately billed."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    timing_status: TimingStatus
    wall_seconds: float | None


class StepCpuAllocation(BaseModel):
    """Measured CPU usage scoped to one observed step."""

    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)

    step_number: int = Field(ge=1)
    step_name: str | None = None
    covered_seconds: float = Field(default=0.0, ge=0)
    used_core_seconds: float | None = Field(default=None, ge=0)
    peak_sampled_cores: float | None = Field(default=None, ge=0)
    source: CpuSource = CpuSource.UNKNOWN

    @property
    def average_cores(self) -> float | None:
        if self.used_core_seconds is None or self.covered_seconds <= 0:
            return None
        return round(self.used_core_seconds / self.covered_seconds, 3)


class RunnerCpuAllocation(BaseModel):
    """Whole job reservation; usage is known only for covered counter intervals."""
    pool: str
    cores: float = Field(gt=0, allow_inf_nan=False)
    occupied_seconds: float = Field(gt=0)
    covered_seconds: float = 0
    used_core_seconds: float | None = None
    peak_sampled_cores: float | None = None
    coverage_scope: CpuScope | None = None
    source: CpuSource | None = None
    peak_scope: CpuScope | None = None
    peak_step_number: int | None = Field(default=None, ge=1)
    peak_step_name: str | None = None
    peak_source: CpuSource | None = None
    steps: list[StepCpuAllocation] = Field(default_factory=list)

    @computed_field
    @property
    def allocated_core_seconds(self) -> float:
        return self.cores * self.occupied_seconds

    @computed_field
    @property
    def unused_core_seconds(self) -> float | None:
        if self.used_core_seconds is None:
            return None
        return self.covered_seconds * self.cores - self.used_core_seconds


class ObservedJobV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    job_id: int
    name: str
    run_attempt: int
    # A linked worker keeps its native job/attempt identity and the attempt that dispatched it.
    source_run_id: int | None = None
    parent_run_attempt: int | None = None
    status: str
    conclusion: str | None
    timing_status: TimingStatus
    started_at: datetime | None
    completed_at: datetime | None
    wall_seconds: float | None
    start_offset_seconds: float | None
    end_offset_seconds: float | None
    #: When the job was queued, from the same origin; None when GitHub gave no creation time.
    queued_offset_seconds: float | None = None
    #: Waiting for a runner: queued (after its needs completed) to started. None when either time is missing.
    queue_seconds: float | None = None
    rounded_minutes: int | None
    rounding_waste_seconds: float | None
    seconds_to_save_minute: float | None
    seconds_until_next_minute: float | None
    runner_labels: list[str] = Field(default_factory=list)
    runner_name: str | None = None
    runner_group_name: str | None = None
    cpu_allocation: RunnerCpuAllocation | None = None
    steps: list[ObservedStepV1] = Field(default_factory=list)


class ObservedGateV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: GateKind
    identity: str
    display_name: str
    status: str
    conclusion: str | None
    matched: bool
    observed_job_id: int | None
    completed_at: datetime | None
    elapsed_from_creation_seconds: float | None
    elapsed_from_run_start_seconds: float | None
    direct_prerequisites: list[DirectPrerequisiteV1]


class RunnerSkuRateV1(BaseModel):
    """Runner label mapped to a catalog SKU, with an optional explicit price override."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sku: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")
    allocated_cores: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    runner_label: str = Field(min_length=1, max_length=128)
    usd_per_minute: Decimal | None = Field(default=None, ge=0)


class RunnerSkuCostV1(BaseModel):
    """Rounded usage and price attributed to one configured runner SKU."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    sku: str
    runner_label: str
    usd_per_minute: Decimal
    raw_runner_seconds: float
    estimated_rounded_runner_minutes: int
    rounding_waste_seconds: float
    estimated_cost_usd: Decimal


class RunnerCostV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    raw_runner_seconds: float
    estimated_rounded_runner_minutes: int
    rounding_waste_seconds: float
    billed_attempts: list[int]
    by_sku: list[RunnerSkuCostV1] = Field(default_factory=list)
    unpriced_rounded_runner_minutes: int = 0
    estimated_cost_usd: Decimal | None = None


class OverlappingRunCostV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: int
    head_sha: str
    conclusion: str | None
    created_at: datetime
    updated_at: datetime | None
    runner_cost: RunnerCostV1


class OverlappingRunnerCostV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    runs: list[OverlappingRunCostV1] = Field(default_factory=list)
    raw_runner_seconds: float = 0.0
    estimated_rounded_runner_minutes: int = 0
    rounding_waste_seconds: float = 0.0
    estimated_cost_usd: Decimal | None = None


#: The repository signal carrying pytest shards, wall and summed test time. The test-selection
#: section shows the same timings, so a sticky with one leaves this signal out.
PYTEST_TIMING_SIGNAL = "pytest_parallelism"


REPOSITORY_SIGNAL_VALUE_LIMIT = 512


class RepositorySignalV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    key: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    label: str = Field(min_length=1, max_length=80)
    value: str = Field(min_length=1, max_length=REPOSITORY_SIGNAL_VALUE_LIMIT)


class PytestTimingMetadata(BaseModel):
    """
    Shard count plus wall/summed pytest seconds, as captured post-run.

    gigaverse-backend called this ``PytestTimingMetadata`` and gigaverse-ai
    called it ``PytestSnapshot``; the fields (and therefore the JSON) were
    identical.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    shard_count: int = Field(ge=1)
    wall_seconds: float | None = Field(default=None, ge=0)
    total_test_seconds: float | None = Field(default=None, ge=0)


class FullSuiteReferenceV1(BaseModel):
    """
    A measured run of the complete default gate, the baseline a narrowed run's saving is against.

    Recorded by the reporter of a green same-repository run whose change reached every test file,
    so nothing forced the full suite (coverage, a schedule, a label). Read back as the median of
    the newest few whose suite size matches.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    timings: PytestTimingMetadata
    #: Test files the run selected, which is every test file its tree had.
    total_files: int = Field(ge=1)
    run_id: int
    head_branch: str
    recorded_at: datetime

    @model_validator(mode="after")
    def validate_measured(self) -> "FullSuiteReferenceV1":
        if not self.timings.wall_seconds or not self.timings.total_test_seconds:
            raise ValueError("a full-suite reference needs measured wall and summed test time")
        return self

    @property
    def test_seconds(self) -> float:
        assert self.timings.total_test_seconds is not None, "validated on construction"
        return self.timings.total_test_seconds

    @property
    def wall_seconds(self) -> float:
        assert self.timings.wall_seconds is not None, "validated on construction"
        return self.timings.wall_seconds


class SkippedLaneReferenceV1(BaseModel):
    """What the jobs a run skipped took on the default branch's last run that executed them all."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: int
    head_branch: str
    #: Reference job names whose family this run skipped, as GitHub names them.
    jobs: list[str] = Field(min_length=1)
    runner_seconds: float = Field(ge=0)


class RunProvenanceV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    repository: str
    workflow_name: str | None
    run_id: int
    run_attempt: int
    head_sha: str
    pull_request_number: int | None
    workflow_created_at: datetime | None
    workflow_run_started_at: datetime | None
    observed_at: datetime


class StickyPhase(StrEnum):
    START = "start"
    PLAN = "plan"
    FINISHED = "finished"


class StickySnapshotV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: int
    run_attempt: int
    # Stored in a separate HTML marker. Old snapshot readers forbid extra fields.
    phase: StickyPhase = Field(default=StickyPhase.FINISHED, exclude=True)
    completed_gates: int
    observed_at: datetime
    #: None reads legacy snapshots that did not identify their gate configuration.
    gate_identities: tuple[str, ...] | None = None

    def markers(self) -> list[str]:
        snapshot = self.model_dump_json().replace("<", r"\u003c").replace(">", r"\u003e")
        return [f"<!-- ci-observability-snapshot {snapshot} -->",
                f"<!-- ci-observability-phase {self.phase} -->"]

    def supersedes(self, other: "StickySnapshotV1") -> bool:
        source, previous_source = (self.run_id, self.run_attempt), (other.run_id, other.run_attempt)
        if source != previous_source:
            return source > previous_source
        if self.phase != other.phase:
            phases = list(StickyPhase)
            return phases.index(self.phase) > phases.index(other.phase)
        if self.gate_identities != other.gate_identities:
            # Counts from different required-gate configurations are not comparable.
            # An unidentified snapshot cannot restore the configuration a newer report replaced.
            return self.gate_identities is not None and self.observed_at > other.observed_at
        return (self.completed_gates, self.observed_at) > (other.completed_gates, other.observed_at)



class CiObservabilityReportV1(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["ci-observability/v1"] = "ci-observability/v1"
    collection_status: CollectionStatus
    collection_errors: list[str] = Field(default_factory=list)
    provenance: RunProvenanceV1
    latest_attempt_jobs: list[ObservedJobV1]
    billing_jobs: list[ObservedJobV1]
    required_gates: list[ObservedGateV1]
    merge_ready_from_creation_seconds: float | None
    merge_ready_from_run_start_seconds: float | None
    workflow_initial_queue_seconds: float | None
    #: Run creation to the FIRST job's start; other jobs can wait much longer (see longest_job_queue_seconds).
    workflow_job_admission_delay_seconds: float | None = None
    merge_ready_after_job_admission_seconds: float | None = None
    #: The longest runner wait of any started latest-attempt job; None when any started job has no queue time.
    longest_job_queue_seconds: float | None = None
    longest_job_queue_name: str | None = None
    longest_latest_job_name: str | None
    longest_latest_job_seconds: float | None
    runner_cost: RunnerCostV1
    overlapping_prior_runner_cost: OverlappingRunnerCostV1 = Field(default_factory=OverlappingRunnerCostV1)
    repository_signals: list[RepositorySignalV1] = Field(default_factory=list, max_length=32)
    extensions: dict[str, JsonValue] = Field(default_factory=dict)
    #: Only on reports that post the sticky, and only when the run uploaded a selection explanation.
    test_selection: SerializeAsAny[BaseModel] | dict[str, JsonValue] | None = None
    #: Only when the run uploaded a pytest-selective lane plan.
    lane_selection: SerializeAsAny[BaseModel] | dict[str, JsonValue] | None = None
    work_selection: WorkSelectionV1 | None = None
    measured_impact: list[ImpactResult] = Field(default_factory=list, max_length=12)
    measurements: list[ExecutionMeasurement] = Field(default_factory=list)
    measurement_errors: list[str] = Field(default_factory=list)
    critical_path: CriticalPathResult | None = None

    @property
    def work_pending(self) -> bool:
        """A successful subset of checks cannot speak for unfinished validation."""
        publisher = self.extensions.get("ci-esta.publisher-job-id")
        for job in self.latest_attempt_jobs:
            if job.status == "completed" or job.job_id == publisher:
                continue
            # Older snapshots predate the publisher ID. Only the active reporting
            # step qualifies, never the job name or a queued reporting step.
            if publisher is None and job.status == "in_progress" and any(
                step.status == "in_progress" and step.name in {
                    "Publish shared CI observability", "Render shared CI observability",
                } for step in job.steps
            ):
                continue
            return True
        return False

    @property
    def first_failed_job(self) -> ObservedJobV1 | None:
        failed = (job for job in self.latest_attempt_jobs if job.conclusion == "failure")
        return min(failed, key=lambda job: (job.completed_at is None, job.completed_at, job.job_id), default=None)

    @property
    def attempt_elapsed_seconds(self) -> float | None:
        """Gate latency for this attempt; retain literal creation metrics separately."""
        if self.work_pending:
            return None
        if self.provenance.run_attempt > 1:
            return self.merge_ready_from_run_start_seconds
        return self.merge_ready_from_creation_seconds

    @field_validator("test_selection", "lane_selection", mode="before")
    @classmethod
    def validate_optional_selection(cls, value, info):
        if value is None:
            return None
        from ci_esta.ci_observability.optional_selection import validate_legacy_section

        return validate_legacy_section(info.field_name, value)

    @model_validator(mode="after")
    def validate_status_errors(self) -> "CiObservabilityReportV1":
        if self.collection_status == CollectionStatus.COMPLETE and self.collection_errors:
            raise ValueError("complete reports cannot contain collection errors")
        if self.collection_status != CollectionStatus.COMPLETE and not self.collection_errors:
            raise ValueError("partial or unavailable reports require a collection error")
        if self.work_selection is not None:
            plan, source = self.work_selection, self.provenance
            if (plan.run_id, plan.run_attempt, plan.head_sha) != (source.run_id, source.run_attempt, source.head_sha):
                raise ValueError("work selection does not match report provenance")
        signal_keys = [signal.key for signal in self.repository_signals]
        source = self.provenance
        for measurement in self.measurements:
            if (measurement.run_id, measurement.run_attempt, measurement.head_sha) != (
                source.run_id,
                source.run_attempt,
                source.head_sha,
            ):
                raise ValueError("measurement does not match report provenance")
        if len(signal_keys) != len(set(signal_keys)):
            raise ValueError("repository signal keys must be unique")
        return self


def __getattr__(name: str):
    # Preserve existing Python consumers without importing their provider for base reporting.
    if name in {"SelectionSectionV1", "LaneSelectionSectionV1"}:
        from ci_esta.ci_observability import python_selection_models

        return getattr(python_selection_models, name)
    raise AttributeError(name)
