from datetime import datetime, timedelta, timezone

import pytest

from ci_esta.ci_observability.models import GitHubRunV1
from ci_esta.ci_observability.prediction import (
    PREDICTION_MIN_SAMPLE,
    PREDICTION_WINDOW,
    CompletedRunTiming,
    Prediction,
    format_half_minute,
    from_github_run,
    predict_duration,
    replay_predictions,
    round_half_minute,
)

T0 = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)


def _run(
    run_id: int,
    *,
    start_offset_s: int,
    duration_s: int | None,
    workflow_id: int = 100,
    workflow_name: str = "CI",
    event: str = "pull_request",
    run_attempt: int = 1,
    status: str = "completed",
    conclusion: str | None = "success",
) -> CompletedRunTiming:
    started = T0 + timedelta(seconds=start_offset_s)
    finished = (started + timedelta(seconds=duration_s)) if duration_s is not None else None
    return CompletedRunTiming(
        run_id=run_id,
        workflow_id=workflow_id,
        workflow_name=workflow_name,
        event=event,
        run_attempt=run_attempt,
        status=status,
        conclusion=conclusion,
        started_at=started,
        finished_at=finished,
    )


def test_round_and_format_half_minute() -> None:
    assert round_half_minute(1) == 30
    assert round_half_minute(14.9) == 30
    assert round_half_minute(44.9) == 30
    assert round_half_minute(45.0) == 60
    assert round_half_minute(181.0) == 180
    assert round_half_minute(195.0) == 210
    assert format_half_minute(30) == "30s"
    assert format_half_minute(180) == "3m"
    assert format_half_minute(210) == "3m 30s"


def test_declines_under_five_comparable_runs() -> None:
    history = [_run(i, start_offset_s=i * 300, duration_s=180) for i in range(1, 5)]
    pred = predict_duration(history, target_started_at=T0 + timedelta(hours=1), workflow_id=100)
    assert pred.seconds is None
    assert pred.sample == 4
    assert pred.available is False
    assert pred.summary_text() == "No prediction yet"
    assert "4" in (pred.reason or "")


def test_excludes_runs_not_yet_finished_when_target_started() -> None:
    """Regression: runs created earlier but finishing at/after target start must NEVER leak."""
    target_start = T0 + timedelta(seconds=1000)
    finished_before = [_run(i, start_offset_s=i * 100, duration_s=120) for i in range(1, 6)]
    # Started before target_start (900s < 1000s), but finished AFTER target_start (1200s > 1000s)!
    leaked_overlapping = _run(99, start_offset_s=900, duration_s=300)
    # Finished at the exact second target started (not strictly before).
    finished_at_exact_start = _run(98, start_offset_s=800, duration_s=200)

    pred = predict_duration(
        [*finished_before, leaked_overlapping, finished_at_exact_start],
        target_started_at=target_start,
        workflow_id=100,
    )
    assert pred.sample == 5
    assert pred.seconds == 120


def test_filters_non_comparable_runs_and_caps_window_at_twenty() -> None:
    # 25 valid runs: oldest 5 take 600s, newest 20 take 180s.
    old_slow = [_run(i, start_offset_s=i * 700, duration_s=600) for i in range(1, 6)]
    recent_fast = [_run(100 + i, start_offset_s=10_000 + i * 300, duration_s=180) for i in range(1, 21)]
    non_comparable = [
        _run(201, start_offset_s=20_000, duration_s=999, conclusion="failure"),
        _run(202, start_offset_s=20_000, duration_s=999, conclusion="cancelled"),
        _run(203, start_offset_s=20_000, duration_s=999, run_attempt=2),
        _run(204, start_offset_s=20_000, duration_s=999, event="push"),
        _run(205, start_offset_s=20_000, duration_s=999, workflow_id=999),
        _run(206, start_offset_s=20_000, duration_s=None, status="in_progress", conclusion=None),
    ]
    pred = predict_duration(
        [*old_slow, *recent_fast, *non_comparable],
        target_started_at=T0 + timedelta(hours=12),
        workflow_id=100,
    )
    assert pred.sample == PREDICTION_WINDOW
    assert pred.seconds == 180
    assert pred.summary_text() == "about 3m"
    assert pred.basis_text() == "Median of 20 earlier passing PR runs."


def test_exceeded_message_omits_duration() -> None:
    pred = Prediction(seconds=180, sample=10)
    assert pred.is_exceeded(run_started_at=T0, observed_at=T0 + timedelta(seconds=180)) is False
    assert pred.is_exceeded(run_started_at=T0, observed_at=T0 + timedelta(seconds=181)) is True
    assert pred.summary_text(exceeded=True) == "Taking longer than predicted"
    assert "3m" not in pred.summary_text(exceeded=True)


def test_from_github_run_prefers_gate_completed_at() -> None:
    gh_run = GitHubRunV1(
        id=42,
        name="Unit tests",
        workflow_id=30095599,
        run_attempt=1,
        event="pull_request",
        status="completed",
        conclusion="success",
        created_at=T0,
        run_started_at=T0,
        updated_at=T0 + timedelta(seconds=360),
        head_sha="a" * 40,
    )
    timing = from_github_run(gh_run, gate_completed_at=T0 + timedelta(seconds=240))
    assert timing.duration_seconds == 240.0


def test_replay_predictions_declines_first_five_and_scores_rest() -> None:
    # 10 non-overlapping runs spaced 400s apart, durations alternating 170s / 190s.
    runs = [
        _run(i, start_offset_s=i * 400, duration_s=170 if i % 2 == 0 else 190)
        for i in range(1, 11)
    ]
    score = replay_predictions(runs)
    assert score.total_targets == 10
    assert score.declined == PREDICTION_MIN_SAMPLE
    assert score.evaluated == 5
    assert score.decline_rate == pytest.approx(0.5)
    assert score.median_abs_error_seconds == 10.0
    assert score.within_half_minute_rate == 1.0
