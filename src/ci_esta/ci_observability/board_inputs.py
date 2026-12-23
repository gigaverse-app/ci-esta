"""How long CI usually takes, as the board reads it."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

PREDICTION_EXTENSION = "ci-esta.prediction"


class Prediction(BaseModel):
    """How long eight in ten recent passing runs took, or why that is unknown."""

    model_config = ConfigDict(frozen=True, extra="ignore")
    low_seconds: float | None = Field(default=None, ge=0)
    high_seconds: float | None = Field(default=None, gt=0)
    sample: int = Field(default=0, ge=0)
    reason: str | None = None


def prediction(extensions: dict[str, JsonValue]) -> Prediction:
    try:
        return Prediction.model_validate(extensions.get(PREDICTION_EXTENSION) or {})
    except ValidationError:
        return Prediction()  # An unreadable optional record must never cost the reader the report.
