"""Pull-request duration range prediction and GraphQL history fetch (Ruling 2).

Predicts the 10th to 90th percentile of up to the last 20 finished, first-attempt,
passing pull-request runs of the same workflow that had strictly finished before the
target run started, rounded outward to half minutes (30s). Declines with
"No prediction yet" when fewer than 5 comparable finished runs exist.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from ci_esta.ci_observability.github import GitHubActionsClient, GitHubGraphQLError
from ci_esta.ci_observability.github_limits import GitHubRateLimitError
from ci_esta.ci_observability.models import GitHubRunV1
from ci_esta.ci_observability.run_history import JOBS_QUERY
from ci_esta.ci_observability.sizing.engine import _quantile
from ci_esta.timing import elapsed_seconds, parse_iso_utc

#: Maximum number of recent comparable finished runs included in the prediction window.
PREDICTION_WINDOW = 20
#: Minimum number of comparable finished runs required to emit a prediction.
PREDICTION_MIN_SAMPLE = 5
#: Endpoints round outward to multiples of 30 seconds to avoid false precision.
PREDICTION_ROUND_SECONDS = 30
#: Number of recent passing PR runs inspected per fetch (fits inside one GraphQL batch).
HISTORY_FETCH_LIMIT = 40


class CompletedRunTiming(BaseModel):
    """One observed workflow run with start and completion timestamps for prediction."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    run_id: int = Field(ge=1)
    workflow_id: int | None = None
    workflow_name: str | None = None
    event: str | None = None
    run_attempt: int = Field(ge=1)
    status: str
    conclusion: str | None = None
    started_at: datetime
    #: Gate completion timestamp (or run completion when no separate gate timestamp exists).
    finished_at: datetime | None = None

    @model_validator(mode="after")
    def require_timezone_aware(self) -> CompletedRunTiming:
        if self.started_at.tzinfo is None:
            raise ValueError("started_at must be timezone-aware")
        if self.finished_at is not None and self.finished_at.tzinfo is None:
            raise ValueError("finished_at must be timezone-aware")
        return self

    @property
    def duration_seconds(self) -> float | None:
        seconds = elapsed_seconds(self.started_at, self.finished_at)
        return seconds if seconds is not None and seconds > 0 else None


class Prediction(BaseModel):
    """Static predicted total duration range for a running pull-request workflow.

    Carries either an outward-rounded 10th-90th percentile range (`low_seconds`,
    `high_seconds`, `sample`) or an explicit abstention (`reason`). Never carries
    elapsed time or time left.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    low_seconds: int | None = Field(default=None, ge=PREDICTION_ROUND_SECONDS)
    high_seconds: int | None = Field(default=None, ge=PREDICTION_ROUND_SECONDS)
    sample: int = Field(default=0, ge=0, le=PREDICTION_WINDOW)
    reason: str | None = None

    @model_validator(mode="after")
    def validate_contract(self) -> Prediction:
        has_low = self.low_seconds is not None
        has_high = self.high_seconds is not None
        if has_low != has_high:
            raise ValueError("low_seconds and high_seconds must both be set or both be None")
        if not has_low and not self.reason:
            raise ValueError("a declined prediction must explain why")
        if has_low and has_high:
            assert self.low_seconds is not None and self.high_seconds is not None
            if self.high_seconds < self.low_seconds:
                raise ValueError("high_seconds must be >= low_seconds")
            if self.sample < PREDICTION_MIN_SAMPLE:
                raise ValueError("a prediction requires at least PREDICTION_MIN_SAMPLE runs")
        return self

    @property
    def available(self) -> bool:
        return self.low_seconds is not None and self.high_seconds is not None

    def is_exceeded(self, *, run_started_at: datetime, observed_at: datetime) -> bool:
        """True only when a scheduled edit occurs strictly past the upper end of the range."""
        if self.high_seconds is None:
            return False
        if run_started_at.tzinfo is None or observed_at.tzinfo is None:
            raise ValueError("timestamps must be timezone-aware")
        return (observed_at - run_started_at).total_seconds() > self.high_seconds

    def range_text(self) -> str | None:
        """Human-readable range (`1 to 4 minutes`, `30s to 3m 30s`, `about 2 minutes`)."""
        if self.low_seconds is None or self.high_seconds is None:
            return None
        low, high = self.low_seconds, self.high_seconds
        if low == high:
            if low % 60 == 0:
                mins = low // 60
                return f"about {mins} {'minute' if mins == 1 else 'minutes'}"
            return f"about {format_half_minute(low)}"
        if low % 60 == 0 and high % 60 == 0:
            return f"{low // 60} to {high // 60} minutes"
        return f"{format_half_minute(low)} to {format_half_minute(high)}"

    def summary_text(self, *, exceeded: bool = False) -> str:
        """Concise static headline text (never elapsed time or a countdown)."""
        if not self.available:
            return "No prediction yet"
        if exceeded:
            return "Longer than usual"
        return f"It usually takes {self.range_text()}."

    def basis_text(self) -> str:
        """Brief provenance stating the target share (never a measured accuracy claim)."""
        if not self.available:
            return f"No prediction yet ({self.reason})."
        return f"8 in 10 of the last {self.sample} passing PR runs."


def format_half_minute(seconds: int) -> str:
    """Format a half-minute-rounded duration cleanly (`3m`, `3m 30s`, `30s`)."""
    minutes, rem = divmod(seconds, 60)
    if minutes == 0:
        return f"{rem}s"
    return f"{minutes}m" if rem == 0 else f"{minutes}m {rem}s"


def from_github_run(
    run: GitHubRunV1,
    *,
    gate_completed_at: datetime | None = None,
) -> CompletedRunTiming:
    """Build a CompletedRunTiming from a GitHubRunV1 and optional exact gate completion time."""
    started = run.run_started_at if run.run_attempt > 1 and run.run_started_at is not None else run.created_at
    finished = gate_completed_at if gate_completed_at is not None else (
        run.updated_at if run.status == "completed" else None
    )
    return CompletedRunTiming(
        run_id=run.id,
        workflow_id=run.workflow_id,
        workflow_name=run.name,
        event=run.event,
        run_attempt=run.run_attempt,
        status=run.status,
        conclusion=run.conclusion,
        started_at=started,
        finished_at=finished,
    )


def _same_workflow(
    candidate: CompletedRunTiming,
    *,
    workflow_id: int | None,
    workflow_name: str | None,
) -> bool:
    if workflow_id is not None:
        return candidate.workflow_id == workflow_id
    if workflow_name is not None:
        return candidate.workflow_name == workflow_name
    return True


def predict_duration(
    history: Sequence[CompletedRunTiming],
    *,
    target_started_at: datetime,
    workflow_id: int | None = None,
    workflow_name: str | None = None,
    exclude_run_id: int | None = None,
) -> Prediction:
    """Predict total run duration range using strictly Ruling 2 (zero future leakage).

    Only completed, first-attempt, passing PR runs of the same workflow whose
    `finished_at` is strictly earlier than `target_started_at` are eligible.
    """
    if target_started_at.tzinfo is None:
        raise ValueError("target_started_at must be timezone-aware")

    eligible: list[CompletedRunTiming] = []
    seen_ids: set[int] = set()
    for run in history:
        if run.run_id in seen_ids or (exclude_run_id is not None and run.run_id == exclude_run_id):
            continue
        if (
            run.status != "completed"
            or run.conclusion != "success"
            or run.event != "pull_request"
            or run.run_attempt != 1
        ):
            continue
        if not _same_workflow(run, workflow_id=workflow_id, workflow_name=workflow_name):
            continue
        if run.finished_at is None or run.finished_at >= target_started_at:
            continue
        if run.duration_seconds is None:
            continue
        seen_ids.add(run.run_id)
        eligible.append(run)

    # Newest finished runs first; break ties deterministically by run_id.
    eligible.sort(key=lambda item: (item.finished_at, item.run_id), reverse=True)
    window = eligible[:PREDICTION_WINDOW]
    sample = len(window)
    if sample < PREDICTION_MIN_SAMPLE:
        return Prediction(
            sample=sample,
            reason=f"only {sample} comparable finished runs (need {PREDICTION_MIN_SAMPLE})",
        )

    durations = [item.duration_seconds for item in window if item.duration_seconds is not None]
    p10 = _quantile(durations, 0.10)
    p90 = _quantile(durations, 0.90)
    assert p10 is not None and p90 is not None
    low = max(PREDICTION_ROUND_SECONDS, math.floor(p10 / PREDICTION_ROUND_SECONDS) * PREDICTION_ROUND_SECONDS)
    high = max(low, math.ceil(p90 / PREDICTION_ROUND_SECONDS) * PREDICTION_ROUND_SECONDS)
    return Prediction(low_seconds=low, high_seconds=high, sample=sample)


def _gate_completed_at(node: dict[str, Any] | None, required_gate_names: frozenset[str]) -> datetime | None:
    checks = (((node or {}).get("checkSuite") or {}).get("checkRuns") or {}).get("nodes") or []
    completed: list[datetime] = []
    for check in checks:
        if not isinstance(check, dict):
            continue
        if check.get("name") not in required_gate_names or check.get("conclusion") != "SUCCESS":
            continue
        parsed = parse_iso_utc(check.get("completedAt"))
        if parsed is not None:
            completed.append(parsed)
    return max(completed) if completed else None


def _collect_prediction_history(
    client: GitHubActionsClient,
    *,
    workflow: int | str,
    target_started_at: datetime,
    required_gate_names: frozenset[str],
    exclude_run_id: int | None,
    lookback_days: int,
) -> list[CompletedRunTiming]:
    since = target_started_at - timedelta(days=lookback_days)
    runs = client.runs_created_between(
        since,
        target_started_at,
        workflow=str(workflow),
        limit=HISTORY_FETCH_LIMIT,
        event="pull_request",
        status="success",
    )
    candidates = [
        run
        for run in runs
        if run.run_attempt == 1
        and run.status == "completed"
        and run.conclusion == "success"
        and run.event == "pull_request"
        and run.id != exclude_run_id
        and run.created_at < target_started_at
        and run.node_id
    ][:HISTORY_FETCH_LIMIT]
    if len(candidates) < PREDICTION_MIN_SAMPLE:
        return [from_github_run(run) for run in candidates]
    if not required_gate_names:
        return [from_github_run(run) for run in candidates]

    # Single GraphQL batch reusing `ci-esta runs`'s JOBS_QUERY (1 point for <=40 runs).
    data = client.graphql(JOBS_QUERY, {"ids": [run.node_id for run in candidates], "after": None})
    nodes = data.get("nodes") or []
    timings: list[CompletedRunTiming] = []
    for run, node in zip(candidates, nodes, strict=False):
        gate_done = _gate_completed_at(node, required_gate_names)
        if gate_done is not None:
            timings.append(from_github_run(run, gate_completed_at=gate_done))
    return timings


def fetch_prediction(
    client: GitHubActionsClient,
    *,
    workflow: int | str,
    target_started_at: datetime,
    required_gate_names: Sequence[str] = (),
    workflow_id: int | None = None,
    workflow_name: str | None = None,
    exclude_run_id: int | None = None,
    lookback_days: int = 30,
    timeout_seconds: float = 10.0,
) -> Prediction:
    """Fetch recent passing PR runs with one GraphQL query and compute a range prediction.

    Enforces a hard wall-clock time limit and fails open on any network, API, GraphQL,
    or timeout error so a missing history never fails the report.
    """
    if target_started_at.tzinfo is None:
        raise ValueError("target_started_at must be timezone-aware")
    if timeout_seconds <= 0:
        return Prediction(reason="history fetch timed out")

    gate_set = frozenset(name for name in required_gate_names if name)
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        future = pool.submit(
            _collect_prediction_history,
            client,
            workflow=workflow,
            target_started_at=target_started_at,
            required_gate_names=gate_set,
            exclude_run_id=exclude_run_id,
            lookback_days=lookback_days,
        )
        history = future.result(timeout=timeout_seconds)
    except TimeoutError:
        return Prediction(reason="history fetch timed out")
    except (
        httpx.HTTPError,
        GitHubGraphQLError,
        GitHubRateLimitError,
        ValidationError,
        KeyError,
        TypeError,
        ValueError,
    ):
        return Prediction(reason="history unavailable")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)

    return predict_duration(
        history,
        target_started_at=target_started_at,
        workflow_id=workflow_id,
        workflow_name=workflow_name,
        exclude_run_id=exclude_run_id,
    )
