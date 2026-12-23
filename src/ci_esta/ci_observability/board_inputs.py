"""What the board reads besides the report's own fields: the lane decisions and the prediction."""

from __future__ import annotations

from datetime import datetime
from typing import Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

LANES_EXTENSION = "ci-esta/lanes/v1"
PREDICTION_EXTENSION = "ci-esta.prediction"
Model = TypeVar("Model", bound=BaseModel)


class LaneSource(BaseModel):
    """The earlier passing job whose result a lane reused."""

    model_config = ConfigDict(frozen=True, extra="ignore")
    run_id: int
    run_attempt: int
    job_url: str | None = None
    completed_at: datetime | None = None
    duration_seconds: float | None = Field(default=None, ge=0)


class LaneDecision(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")
    key: str
    job_name: str
    decision: Literal["reused", "execute"]
    reason_code: str | None = None
    source: LaneSource | None = None


class LaneRecord(BaseModel):
    """`lanes.json`, schema `ci-esta/lanes/v1`: why each lane rested or ran."""

    model_config = ConfigDict(frozen=True, extra="ignore")
    planner_job: str | None = None
    lanes: list[LaneDecision]


class Prediction(BaseModel):
    """How long eight in ten recent passing runs took, or why that is unknown."""

    model_config = ConfigDict(frozen=True, extra="ignore")
    low_seconds: float | None = Field(default=None, ge=0)
    high_seconds: float | None = Field(default=None, gt=0)
    sample: int = Field(default=0, ge=0)
    reason: str | None = None


def _read(model: type[Model], value: JsonValue) -> Model | None:
    # An unreadable optional record must never cost the reader the report.
    try:
        return None if value is None else model.model_validate(value)
    except ValidationError:
        return None


def lane_record(extensions: dict[str, JsonValue]) -> LaneRecord | None:
    return _read(LaneRecord, extensions.get(LANES_EXTENSION))


def prediction(extensions: dict[str, JsonValue]) -> Prediction:
    return _read(Prediction, extensions.get(PREDICTION_EXTENSION)) or Prediction()
