"""Frozen pull-request duration prediction and historical replay scoring.

Implements Ruling 2: the median of the last 20 finished first-attempt passing
pull-request runs of the same workflow that finished strictly before the target
run started, rounded to the nearest half minute (30 seconds). With fewer than 5
comparable finished runs, declines with "No prediction yet".
"""

from __future__ import annotations

import statistics
from collections.abc import Sequence
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ci_esta.ci_observability.models import GitHubRunV1

#: Maximum number of recent comparable finished runs included in the median.
PREDICTION_WINDOW = 20
#: Minimum number of comparable finished runs required to emit a prediction.
PREDICTION_MIN_SAMPLE = 5
#: Predictions round to the nearest half minute to avoid false precision.
PREDICTION_ROUND_SECONDS = 30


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
        if self.finished_at is None:
            return None
        seconds = (self.finished_at - self.started_at).total_seconds()
        return seconds if seconds > 0 else None


class Prediction(BaseModel):
    """Static predicted total duration for a running pull-request workflow.

    Carries either a half-minute-rounded total (`seconds`, `sample`) or an explicit
    abstention (`seconds=None`, `reason`). Never carries elapsed time or time left.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    seconds: int | None = Field(default=None, ge=PREDICTION_ROUND_SECONDS)
    sample: int = Field(default=0, ge=0, le=PREDICTION_WINDOW)
    reason: str | None = None
    p25_seconds: float | None = Field(default=None, ge=0)
    p75_seconds: float | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def validate_contract(self) -> Prediction:
        if self.seconds is None and not self.reason:
            raise ValueError("a declined prediction must explain why")
        if self.seconds is not None and self.sample < PREDICTION_MIN_SAMPLE:
            raise ValueError("a prediction requires at least PREDICTION_MIN_SAMPLE runs")
        return self

    @property
    def available(self) -> bool:
        return self.seconds is not None

    def is_exceeded(self, *, run_started_at: datetime, observed_at: datetime) -> bool:
        """True when a scheduled edit occurs after the predicted total has elapsed."""
        if self.seconds is None:
            return False
        if run_started_at.tzinfo is None or observed_at.tzinfo is None:
            raise ValueError("timestamps must be timezone-aware")
        return (observed_at - run_started_at).total_seconds() > self.seconds

    def summary_text(self, *, exceeded: bool = False) -> str:
        """Concise static headline text (never elapsed time or a countdown)."""
        if self.seconds is None:
            return "No prediction yet"
        if exceeded:
            return "Taking longer than predicted"
        return f"about {format_half_minute(self.seconds)}"

    def basis_text(self) -> str:
        """Brief provenance statement for the prediction or abstention."""
        if self.seconds is None:
            return f"No prediction yet ({self.reason})."
        return f"Median of {self.sample} earlier passing PR runs."


class ReplayScore(BaseModel):
    """Chronological out-of-sample replay metrics for the frozen prediction rule."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    total_targets: int = Field(ge=0)
    evaluated: int = Field(ge=0)
    declined: int = Field(ge=0)
    decline_rate: float = Field(ge=0, le=1)
    median_abs_error_seconds: float | None = Field(default=None, ge=0)
    worst_tenth_abs_error_seconds: float | None = Field(default=None, ge=0)
    iqr_coverage_rate: float | None = Field(default=None, ge=0, le=1)
    within_half_minute_rate: float | None = Field(default=None, ge=0, le=1)


def round_half_minute(seconds: float) -> int:
    """Round a positive duration to the nearest 30 seconds (minimum 30s)."""
    if seconds <= 0:
        raise ValueError("duration must be positive")
    halves = (Decimal(str(seconds)) / Decimal(PREDICTION_ROUND_SECONDS)).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    )
    return max(PREDICTION_ROUND_SECONDS, int(halves) * PREDICTION_ROUND_SECONDS)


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


def _percentile(sorted_values: Sequence[float], q: float) -> float:
    idx = min(len(sorted_values) - 1, max(0, int(round(q * (len(sorted_values) - 1)))))
    return sorted_values[idx]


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
    """Predict total run duration using strictly Ruling 2 (zero future leakage).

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
            seconds=None,
            sample=sample,
            reason=f"only {sample} comparable finished runs (need {PREDICTION_MIN_SAMPLE})",
        )

    durations = sorted(item.duration_seconds for item in window if item.duration_seconds is not None)
    raw_median = statistics.median(durations)
    return Prediction(
        seconds=round_half_minute(raw_median),
        sample=sample,
        reason=None,
        p25_seconds=round(_percentile(durations, 0.25), 1),
        p75_seconds=round(_percentile(durations, 0.75), 1),
    )


def replay_predictions(
    runs: Sequence[CompletedRunTiming],
    *,
    target_conclusions: Sequence[str] = ("success",),
    first_attempt_only: bool = True,
) -> ReplayScore:
    """Replay the frozen rule chronologically across saved history with zero leakage.

    Every target run is scored using only runs from `runs` that had strictly finished
    before that target run started (`candidate.finished_at < target.started_at`).
    """
    targets = [
        run
        for run in runs
        if run.status == "completed"
        and run.event == "pull_request"
        and (not first_attempt_only or run.run_attempt == 1)
        and run.conclusion in target_conclusions
        and run.duration_seconds is not None
    ]
    targets.sort(key=lambda item: (item.started_at, item.run_id))

    abs_errors: list[float] = []
    in_iqr = 0
    within_30 = 0
    declined = 0

    for target in targets:
        pred = predict_duration(
            runs,
            target_started_at=target.started_at,
            workflow_id=target.workflow_id,
            workflow_name=target.workflow_name,
            exclude_run_id=target.run_id,
        )
        if pred.seconds is None:
            declined += 1
            continue
        actual = target.duration_seconds
        assert actual is not None
        err = abs(actual - pred.seconds)
        abs_errors.append(err)
        if pred.p25_seconds is not None and pred.p75_seconds is not None and pred.p25_seconds <= actual <= pred.p75_seconds:
            in_iqr += 1
        if err <= PREDICTION_ROUND_SECONDS:
            within_30 += 1

    total = len(targets)
    evaluated = len(abs_errors)
    if evaluated == 0:
        return ReplayScore(
            total_targets=total,
            evaluated=0,
            declined=declined,
            decline_rate=round(declined / total, 4) if total else 0.0,
        )

    sorted_errs = sorted(abs_errors)
    return ReplayScore(
        total_targets=total,
        evaluated=evaluated,
        declined=declined,
        decline_rate=round(declined / total, 4),
        median_abs_error_seconds=round(statistics.median(sorted_errs), 1),
        worst_tenth_abs_error_seconds=round(_percentile(sorted_errs, 0.90), 1),
        iqr_coverage_rate=round(in_iqr / evaluated, 4),
        within_half_minute_rate=round(within_30 / evaluated, 4),
    )
