import json
import time
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone

import httpx

from ci_esta.ci_observability.github import GitHubActionsClient
from ci_esta.ci_observability.models import GitHubRunV1
from ci_esta.ci_observability.prediction import (
    PREDICTION_MIN_SAMPLE,
    PREDICTION_WINDOW,
    CompletedRunTiming,
    Prediction,
    fetch_prediction,
    format_half_minute,
    from_github_run,
    predict_duration,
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


def _replay_range_coverage(runs: Sequence[CompletedRunTiming]) -> tuple[int, int, int, float]:
    """Chronological out-of-sample replay helper (kept out of product code)."""
    targets = sorted(
        (
            run
            for run in runs
            if run.status == "completed"
            and run.event == "pull_request"
            and run.run_attempt == 1
            and run.conclusion == "success"
            and run.duration_seconds is not None
        ),
        key=lambda item: (item.started_at, item.run_id),
    )
    declined = evaluated = hits = 0
    for target in targets:
        pred = predict_duration(
            runs,
            target_started_at=target.started_at,
            workflow_id=target.workflow_id,
            workflow_name=target.workflow_name,
            exclude_run_id=target.run_id,
        )
        if not pred.available:
            declined += 1
            continue
        assert pred.low_seconds is not None and pred.high_seconds is not None
        actual = target.duration_seconds
        assert actual is not None
        evaluated += 1
        if pred.low_seconds <= actual <= pred.high_seconds:
            hits += 1
    return len(targets), evaluated, declined, (hits / evaluated if evaluated else 0.0)


def test_format_range_and_single_value_wording() -> None:
    assert format_half_minute(30) == "30s"
    assert format_half_minute(180) == "3m"
    assert format_half_minute(210) == "3m 30s"

    whole = Prediction(low_seconds=60, high_seconds=240, sample=20)
    assert whole.range_text() == "1 to 4 minutes"
    assert whole.summary_text() == "It usually takes 1 to 4 minutes."
    assert whole.basis_text() == "8 in 10 of the last 20 passing PR runs."

    half = Prediction(low_seconds=30, high_seconds=210, sample=12)
    assert half.range_text() == "30s to 3m 30s"
    assert half.summary_text() == "It usually takes 30s to 3m 30s."
    assert half.basis_text() == "8 in 10 of the last 12 passing PR runs."

    collapsed_whole = Prediction(low_seconds=120, high_seconds=120, sample=8)
    assert collapsed_whole.range_text() == "about 2 minutes"
    assert collapsed_whole.summary_text() == "It usually takes about 2 minutes."

    collapsed_half = Prediction(low_seconds=90, high_seconds=90, sample=8)
    assert collapsed_half.range_text() == "about 1m 30s"
    assert collapsed_half.summary_text() == "It usually takes about 1m 30s."


def test_declines_under_five_comparable_runs() -> None:
    history = [_run(i, start_offset_s=i * 300, duration_s=180) for i in range(1, 5)]
    pred = predict_duration(history, target_started_at=T0 + timedelta(hours=1), workflow_id=100)
    assert pred.low_seconds is None
    assert pred.high_seconds is None
    assert pred.sample == 4
    assert pred.available is False
    assert pred.summary_text() == "No prediction yet"
    assert "4" in (pred.reason or "")


def test_excludes_runs_not_yet_finished_when_target_started() -> None:
    """Regression: runs created earlier but finishing at/after target start must NEVER leak."""
    target_start = T0 + timedelta(seconds=1000)
    finished_before = [_run(i, start_offset_s=i * 100, duration_s=120) for i in range(1, 6)]
    leaked_overlapping = _run(99, start_offset_s=900, duration_s=300)
    finished_at_exact_start = _run(98, start_offset_s=800, duration_s=200)

    pred = predict_duration(
        [*finished_before, leaked_overlapping, finished_at_exact_start],
        target_started_at=target_start,
        workflow_id=100,
    )
    assert pred.sample == 5
    assert pred.low_seconds == 120
    assert pred.high_seconds == 120


def test_outward_half_minute_rounding_and_window_cap() -> None:
    # 25 valid runs: oldest 5 take 900s (must fall outside last-20 window).
    old_slow = [_run(i, start_offset_s=i * 1000, duration_s=900) for i in range(1, 6)]
    # 20 recent runs: durations 65..255 step 10 -> p10=75 (floors to 60), p90=235 (ceils to 240).
    recent = [_run(100 + i, start_offset_s=10_000 + i * 400, duration_s=65 + i * 10) for i in range(20)]
    non_comparable = [
        _run(201, start_offset_s=20_000, duration_s=999, conclusion="failure"),
        _run(202, start_offset_s=20_000, duration_s=999, conclusion="cancelled"),
        _run(203, start_offset_s=20_000, duration_s=999, run_attempt=2),
        _run(204, start_offset_s=20_000, duration_s=999, event="push"),
        _run(205, start_offset_s=20_000, duration_s=999, workflow_id=999),
        _run(206, start_offset_s=20_000, duration_s=None, status="in_progress", conclusion=None),
    ]
    pred = predict_duration(
        [*old_slow, *recent, *non_comparable],
        target_started_at=T0 + timedelta(hours=12),
        workflow_id=100,
    )
    assert pred.sample == PREDICTION_WINDOW
    assert pred.low_seconds == 60
    assert pred.high_seconds == 240
    assert pred.summary_text() == "It usually takes 1 to 4 minutes."
    assert pred.basis_text() == "8 in 10 of the last 20 passing PR runs."


def test_exceeded_applies_only_past_upper_end_and_omits_duration() -> None:
    pred = Prediction(low_seconds=60, high_seconds=240, sample=10)
    assert pred.is_exceeded(run_started_at=T0, observed_at=T0 + timedelta(seconds=180)) is False
    assert pred.is_exceeded(run_started_at=T0, observed_at=T0 + timedelta(seconds=240)) is False
    assert pred.is_exceeded(run_started_at=T0, observed_at=T0 + timedelta(seconds=241)) is True
    assert pred.summary_text(exceeded=True) == "Longer than usual"
    assert "4" not in pred.summary_text(exceeded=True)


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


def test_chronological_replay_declines_first_five_and_covers_range() -> None:
    runs = [
        _run(i, start_offset_s=i * 400, duration_s=100 + (i % 4) * 30)
        for i in range(1, 15)
    ]
    total, evaluated, declined, coverage = _replay_range_coverage(runs)
    assert total == 14
    assert declined == PREDICTION_MIN_SAMPLE
    assert evaluated == 9
    assert coverage == 1.0


def test_fetch_prediction_uses_one_graphql_query_and_required_gate_times() -> None:
    target_start = T0 + timedelta(hours=5)
    # 6 completed PR runs + 1 still unfinished at target_start (excluded by finished_at < target_start)
    durations = [75, 110, 140, 175, 200, 225]
    rest_runs = []
    gql_by_node_id = {}
    for idx, dur in enumerate(durations, start=1):
        started = T0 + timedelta(minutes=idx * 20)
        gate_done = started + timedelta(seconds=dur)
        updated = gate_done + timedelta(seconds=90)  # post-gate reporting tail must NOT pollute duration
        rest_runs.append(
            {
                "id": 1000 + idx,
                "node_id": f"WFR_{idx}",
                "name": "Validation",
                "workflow_id": 77,
                "run_attempt": 1,
                "event": "pull_request",
                "status": "completed",
                "conclusion": "success",
                "created_at": started.isoformat(),
                "run_started_at": started.isoformat(),
                "updated_at": updated.isoformat(),
                "head_sha": "a" * 40,
            }
        )
        gql_by_node_id[f"WFR_{idx}"] = {
            "checkSuite": {
                "checkRuns": {
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                    "nodes": [
                        {
                            "id": f"CR_{idx}",
                            "databaseId": 5000 + idx,
                            "name": "Validation gate",
                            "status": "COMPLETED",
                            "conclusion": "SUCCESS",
                            "startedAt": (gate_done - timedelta(seconds=5)).isoformat(),
                            "completedAt": gate_done.isoformat(),
                        }
                    ],
                }
            }
        }

    calls = {"rest": 0, "graphql": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/graphql"):
            calls["graphql"] += 1
            body = json.loads(request.content)
            ids = body["variables"]["ids"]
            assert len(ids) == 6
            return httpx.Response(
                200,
                json={"data": {"rateLimit": {"cost": 1}, "nodes": [gql_by_node_id[nid] for nid in ids]}},
            )
        calls["rest"] += 1
        assert "/actions/workflows/77/runs" in request.url.path
        return httpx.Response(200, json={"total_count": len(rest_runs), "workflow_runs": rest_runs})

    client = GitHubActionsClient("o/r", "tok", transport=httpx.MockTransport(handler))
    try:
        pred = fetch_prediction(
            client,
            workflow=77,
            target_started_at=target_start,
            required_gate_names=("Validation gate",),
            workflow_id=77,
        )
    finally:
        client.close()

    assert calls == {"rest": 1, "graphql": 1}
    assert pred.available is True
    assert pred.sample == 6
    # Gate durations [75..225] (NOT updated_at [165..315]): p10=75 -> 60, p90=225 -> 240.
    assert pred.low_seconds == 60
    assert pred.high_seconds == 240


def test_fetch_prediction_fails_open_on_error_and_timeout() -> None:
    def failing_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    client = GitHubActionsClient("o/r", "tok", transport=httpx.MockTransport(failing_handler))
    try:
        pred = fetch_prediction(client, workflow="ci.yml", target_started_at=T0 + timedelta(hours=1))
    finally:
        client.close()
    assert pred.available is False
    assert pred.summary_text() == "No prediction yet"
    assert pred.reason == "history unavailable"

    def slow_handler(_: httpx.Request) -> httpx.Response:
        time.sleep(0.25)
        return httpx.Response(200, json={"total_count": 0, "workflow_runs": []})

    slow_client = GitHubActionsClient("o/r", "tok", transport=httpx.MockTransport(slow_handler))
    try:
        timed_out = fetch_prediction(
            slow_client,
            workflow="ci.yml",
            target_started_at=T0 + timedelta(hours=1),
            timeout_seconds=0.05,
        )
    finally:
        slow_client.close()
    assert timed_out.available is False
    assert timed_out.reason == "history fetch timed out"
