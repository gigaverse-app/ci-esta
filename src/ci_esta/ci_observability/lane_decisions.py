"""Explanations from the planner. Only verified reuse measurements establish proof."""

import re
from collections import Counter
from collections.abc import Sequence
from typing import TYPE_CHECKING, Annotated, Literal, Self, TypeVar

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PositiveInt, model_validator

from ci_esta.ci_observability.job_names import job_family
from ci_esta.measurements import ReusedLane, ReuseMeasurement

if TYPE_CHECKING:
    from ci_esta.ci_observability.github import GitHubActionsClient
    from ci_esta.ci_observability.models import GitHubJobV1, GitHubRunV1, ObservedJobV1
    from ci_esta.measurements import ExecutionMeasurement

Job = TypeVar("Job", "GitHubJobV1", "ObservedJobV1")
LANES_EXTENSION = "ci-esta/lanes/v1"
Code = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,79}$")]
Name = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^[^\r\n]+$")]


class LaneSource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: PositiveInt
    run_attempt: PositiveInt
    job_url: Name
    completed_at: AwareDatetime | None
    timing_reason: Code | None = None
    duration_seconds: float | None = Field(ge=0, allow_inf_nan=False)


class LaneDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    key: Name
    job_name: Name
    decision: Literal["execute", "reused"]
    reason_code: Code | None
    source: LaneSource | None
    pr_reason: Code | None = None
    default_branch_reason: Code | None = None

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if self.decision == "execute" and (self.source is not None or not self.reason_code):
            raise ValueError("Fresh work requires a reason and no source")
        if self.decision == "reused" and self.source is None:
            raise ValueError("Reuse requires source provenance")
        return self


class LaneRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, serialize_by_alias=True)

    schema_version: Literal["ci-esta/lanes/v1"] = Field(alias="schema")
    repository: Name
    run_id: PositiveInt
    run_attempt: PositiveInt
    head_sha: str = Field(pattern=r"^[a-f0-9]{40}$")
    planner_job: Name
    lanes: list[LaneDecision] = Field(max_length=256)

    @model_validator(mode="after")
    def unique_keys(self) -> Self:
        if len({lane.key for lane in self.lanes}) != len(self.lanes):
            raise ValueError("Duplicate lane key")
        return self


def lane_jobs(name: str, jobs: Sequence[Job]) -> list[Job]:
    """The jobs that carry a planned lane. A skipped reusable workflow never expands: GitHub lists only its caller."""
    return [job for job in jobs if job.name == name] or [
        job for job in jobs if job.conclusion == "skipped" and name.startswith(f"{job.name} / ")]


def _verify_lane(
    lane: LaneDecision,
    *,
    repository: str,
    run: "GitHubRunV1",
    jobs: list["GitHubJobV1"],
    known_jobs: set[str],
    proof: list[ReusedLane],
) -> LaneDecision | None:
    # While planning, future jobs may not yet appear in GitHub's list.
    if run.status == "completed" and job_family(lane.job_name) not in known_jobs and not lane_jobs(lane.job_name, jobs):
        return None
    related = [p for p in proof if p.lane == lane.key or job_family(p.job) == job_family(lane.job_name)]
    if not lane.source:
        return lane if not related else None
    source = lane.source
    base = f"https://github.com/{repository}/actions/runs/{source.run_id}"
    if not related or any(
        p.lane != lane.key or job_family(p.job) != job_family(lane.job_name)
        or (p.source_run_id, p.source_attempt) != (source.run_id, source.run_attempt)
        for p in related
    ):
        return None
    urls = {f"{base}/job/{p.source_job_id}" for p in related}
    if source.job_url not in {base, *urls}:
        return None
    seconds = related[0].source_seconds if len(related) == 1 else None
    return lane.model_copy(update={
        "source": source.model_copy(update={
            "duration_seconds": seconds,
            "timing_reason": None if seconds is not None else source.timing_reason or "duration_unverified",
        })
    })


def read_lane_record(
    client: "GitHubActionsClient", run: "GitHubRunV1", jobs: list["GitHubJobV1"],
    measurements: list["ExecutionMeasurement"],
) -> LaneRecord | None:
    """Use the run artifact snapshot. A malformed explanation never invalidates a receipt."""
    workflow = re.sub(r"[^a-zA-Z0-9_.-]+", "-", run.name)
    name_pattern = re.compile(rf"^ci-esta-lanes-{re.escape(workflow)}(?:-[0-9a-f]{{12}})?-{run.run_attempt}$")
    try:
        matches = sorted(
            (
                a for a in client.artifact_snapshot(run.id)
                if name_pattern.fullmatch(a.name)
                and a.from_same_repository
                and a.workflow_run
                and a.workflow_run.id == run.id
            ),
            key=lambda a: (a.id, a.name),
        )
        if not matches or len({a.name for a in matches}) != len(matches):
            return None

        valid_records: list[LaneRecord] = []
        for item in matches:
            try:
                record = LaneRecord.model_validate_json(client.read_single_file_artifact(item.id))
            except Exception as error:
                print(f"::warning::Lane explanation {item.name} unavailable ({type(error).__name__})")
                continue
            if (record.repository, record.run_id, record.run_attempt, record.head_sha) != (
                client.repository, run.id, run.run_attempt, run.head_sha
            ):
                continue
            planners = [j for j in jobs if j.name == record.planner_job and j.run_attempt == run.run_attempt]
            if len(planners) != 1 or planners[0].conclusion != "success":
                continue
            valid_records.append(record)

        if not valid_records:
            return None

        key_counts = Counter(lane.key for record in valid_records for lane in record.lanes)
        colliding_keys = {key for key, count in key_counts.items() if count > 1}
        if colliding_keys:
            print(
                "::warning::Dropped colliding duplicate lane key(s) across lane explanation artifacts: "
                f"{', '.join(sorted(colliding_keys))}"
            )

        proof = [lane for item in measurements if isinstance(item, ReuseMeasurement) for lane in item.lanes]
        known_jobs = {job_family(job.name) for job in jobs if job.run_attempt == run.run_attempt}
        had_declared_lanes = any(record.lanes for record in valid_records)
        accepted: list[LaneDecision] = []
        for record in valid_records:
            for lane in record.lanes:
                if lane.key in colliding_keys:
                    continue
                verified = _verify_lane(
                    lane,
                    repository=client.repository,
                    run=run,
                    jobs=jobs,
                    known_jobs=known_jobs,
                    proof=proof,
                )
                if verified is not None:
                    accepted.append(verified)

        if not accepted and (had_declared_lanes or proof):
            return None
        return LaneRecord(
            schema=LANES_EXTENSION,
            repository=client.repository,
            run_id=run.id,
            run_attempt=run.run_attempt,
            head_sha=run.head_sha,
            planner_job=valid_records[0].planner_job,
            lanes=accepted,
        )
    except Exception as error:
        print(f"::warning::Lane explanations unavailable ({type(error).__name__})")
        return None
