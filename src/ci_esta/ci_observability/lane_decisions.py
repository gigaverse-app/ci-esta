"""Explanations from the planner. Only verified reuse measurements establish proof."""

from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PositiveInt, model_validator

LANES_EXTENSION = "ci-esta/lanes/v1"
Code = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,79}$")]
Name = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^[^\r\n]+$")]


class LaneSource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: PositiveInt
    run_attempt: PositiveInt
    job_url: Name
    completed_at: AwareDatetime | None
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
