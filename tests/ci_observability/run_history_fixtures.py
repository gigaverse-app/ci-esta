"""A stand-in for the run history GitHub returns, for tests that run the whole reporting action."""

import pytest

from ci_esta.ci_observability import action
from ci_esta.ci_observability.prediction import Prediction

USUAL = Prediction(low_seconds=60, high_seconds=240, sample=20)


@pytest.fixture(autouse=True)
def usual_run_time(monkeypatch: pytest.MonkeyPatch) -> Prediction:
    """Without this every such test would wait for a network lookup to time out."""
    monkeypatch.setattr(action, "fetch_prediction", lambda *_, **__: USUAL)
    return USUAL
