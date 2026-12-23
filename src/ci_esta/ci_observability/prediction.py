"""Pull-request duration range prediction and single-query GraphQL history fetch (Ruling 2)."""

from __future__ import annotations

import math
import threading
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ci_esta.ci_observability.github import GitHubActionsClient
from ci_esta.ci_observability.run_history import JOBS_QUERY
from ci_esta.timing import elapsed_seconds, parse_iso_utc

#: Where a report keeps the usual time it was compared with.
PREDICTION_EXTENSION = "ci-esta.prediction"
PREDICTION_WINDOW = 20
PREDICTION_MIN_SAMPLE = 5
PREDICTION_ROUND_SECONDS = 30
HISTORY_FETCH_LIMIT = 40


class Prediction(BaseModel):
    """A range holding at least 8 in 10 of the sampled runs, rounded outward, or why there is none."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    low_seconds: int | None = Field(default=None, ge=0)
    high_seconds: int | None = Field(default=None, ge=PREDICTION_ROUND_SECONDS)
    sample: int = Field(default=0, ge=0, le=PREDICTION_WINDOW)
    reason: str | None = None

    @model_validator(mode="after")
    def validate_contract(self) -> Prediction:
        if (self.low_seconds is None) != (self.high_seconds is None):
            raise ValueError("low_seconds and high_seconds must both be set or both be None")
        if self.low_seconds is None:
            if not self.reason:
                raise ValueError("a declined prediction must explain why")
            return self
        assert self.high_seconds is not None
        if self.high_seconds < self.low_seconds or self.sample < PREDICTION_MIN_SAMPLE:
            raise ValueError("invalid prediction bounds or sample")
        return self

    @property
    def available(self) -> bool:
        return self.low_seconds is not None and self.high_seconds is not None

    def is_exceeded(self, *, run_started_at: datetime, observed_at: datetime) -> bool:
        """True only past the upper end of the range."""
        if self.high_seconds is None:
            return False
        if run_started_at.tzinfo is None or observed_at.tzinfo is None:
            raise ValueError("timestamps must be timezone-aware")
        return (observed_at - run_started_at).total_seconds() > self.high_seconds

    def range_text(self) -> str | None:
        if self.low_seconds is None or self.high_seconds is None:
            return None
        low, high = self.low_seconds, self.high_seconds
        if low == 0:
            return "under 1 minute" if high < 60 else f"up to {'1 minute' if high == 60 else format_half_minute(high)}"
        if low == high:
            return (
                f"about {low // 60} {'minute' if low == 60 else 'minutes'}"
                if low % 60 == 0
                else f"about {format_half_minute(low)}"
            )
        if low % 60 == 0 and high % 60 == 0:
            return f"{low // 60} to {high // 60} minutes"
        return f"{format_half_minute(low)} to {format_half_minute(high)}"

    def summary_text(self, *, exceeded: bool = False) -> str:
        if not self.available:
            return "No prediction yet"
        return "Longer than usual" if exceeded else f"It usually takes {self.range_text()}."

    def basis_text(self) -> str:
        if not self.available:
            return f"No prediction yet ({self.reason})."
        return f"Based on the last {self.sample} passing PR runs, up to the required check."


def format_half_minute(seconds: int) -> str:
    minutes, rem = divmod(seconds, 60)
    if minutes == 0:
        return f"{rem}s"
    return f"{minutes}m" if rem == 0 else f"{minutes}m {rem}s"


def predict_duration(completed: Sequence[tuple[datetime, float]], *, target_started_at: datetime) -> Prediction:
    """The range of `(finished_at, duration)` pairs without a tenth at each end: observed times, never interpolated."""
    if target_started_at.tzinfo is None:
        raise ValueError("target_started_at must be timezone-aware")
    eligible: list[tuple[datetime, float]] = []
    for finished_at, duration in completed:
        if finished_at.tzinfo is None:
            raise ValueError("finished_at must be timezone-aware")
        if finished_at < target_started_at and duration > 0:
            eligible.append((finished_at, duration))
    eligible.sort(key=lambda item: item[0], reverse=True)
    window = eligible[:PREDICTION_WINDOW]
    sample = len(window)
    if sample < PREDICTION_MIN_SAMPLE:
        return Prediction(sample=sample, reason=f"only {sample} comparable finished runs (need {PREDICTION_MIN_SAMPLE})")
    durations = sorted(duration for _, duration in window)
    low = math.floor(durations[sample // 10] / PREDICTION_ROUND_SECONDS) * PREDICTION_ROUND_SECONDS
    high = math.ceil(durations[-1 - sample // 10] / PREDICTION_ROUND_SECONDS) * PREDICTION_ROUND_SECONDS
    return Prediction(low_seconds=low, high_seconds=high, sample=sample)


def _gate_completed_at(node: dict[str, Any] | None, gate_names: frozenset[str]) -> datetime | None:
    """When the last required check passed; None unless every one of them did."""
    checks = (((node or {}).get("checkSuite") or {}).get("checkRuns") or {}).get("nodes") or []
    done = {
        check["name"]: parsed
        for check in checks
        if isinstance(check, dict) and check.get("name") in gate_names and check.get("conclusion") == "SUCCESS"
        and (parsed := parse_iso_utc(check.get("completedAt"))) is not None
    }
    return max(done.values()) if done.keys() == gate_names else None


def fetch_prediction(
    client: GitHubActionsClient, *, workflow: int | str, target_started_at: datetime,
    required_gate_names: Sequence[str] = (), exclude_run_id: int | None = None,
    lookback_days: int = 30, timeout_seconds: float = 10.0,
) -> Prediction:
    """Fetch recent passing PR gate times (1 REST + 1 GraphQL query) with daemon-thread timeout and fail-open."""
    if target_started_at.tzinfo is None:
        raise ValueError("target_started_at must be timezone-aware")
    gate_names = frozenset(name for name in required_gate_names if name)
    if not gate_names:
        return Prediction(reason="required gate names not configured")
    if timeout_seconds <= 0:
        return Prediction(reason="history fetch timed out")

    result: list[list[tuple[datetime, float]]] = []
    failed = False

    def worker() -> None:
        nonlocal failed
        try:
            runs = client.runs_created_between(
                target_started_at - timedelta(days=lookback_days), target_started_at,
                workflow=str(workflow), limit=HISTORY_FETCH_LIMIT, event="pull_request", status="success",
            )
            candidates = [
                run for run in runs
                if run.run_attempt == 1 and run.status == "completed" and run.conclusion == "success"
                and run.event == "pull_request" and run.id != exclude_run_id
                and (run.updated_at or run.created_at) < target_started_at and run.node_id
            ][:HISTORY_FETCH_LIMIT]
            if not candidates:
                result.append([])
                return
            data = client.graphql(JOBS_QUERY, {"ids": [run.node_id for run in candidates], "after": None})
            result.append([
                (gate_done, dur)
                for run, node in zip(candidates, data.get("nodes") or [], strict=False)
                if (gate_done := _gate_completed_at(node, gate_names)) is not None
                and (dur := elapsed_seconds(run.created_at, gate_done)) is not None and dur > 0
            ])
        except Exception:
            failed = True

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    thread.join(timeout=timeout_seconds)
    if thread.is_alive():
        return Prediction(reason="history fetch timed out")
    if failed or not result:
        return Prediction(reason="history unavailable")
    return predict_duration(result[0], target_started_at=target_started_at)
