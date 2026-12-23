import json
import threading
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import httpx
import pytest

from ci_esta.ci_observability.action import ActionConfig, _usual_time, publish_progress
from ci_esta.ci_observability.github import GitHubActionsClient
from ci_esta.ci_observability.models import (
    ActionsJobGateSelectorV1,
    CommitStatusGateSelectorV1,
    GitHubRunV1,
    StickyPhase,
)
from ci_esta.ci_observability.prediction import (
    PREDICTION_MIN_SAMPLE,
    PREDICTION_WINDOW,
    Prediction,
    fetch_prediction,
    format_half_minute,
    predict_duration,
)

T0 = datetime(2026, 12, 22, 12, 0, 0, tzinfo=timezone.utc)


def _pair(start_offset_s: int, duration_s: float) -> tuple[datetime, float]:
    return (T0 + timedelta(seconds=start_offset_s + duration_s), duration_s)


def _replay_range_coverage(runs: Sequence[tuple[datetime, datetime, float]]) -> tuple[int, int, int, float]:
    """Chronological out-of-sample replay over `(started_at, finished_at, duration)` tuples."""
    ordered = sorted(runs, key=lambda item: item[0])
    declined = evaluated = hits = 0
    for idx, (started_at, _, actual) in enumerate(ordered):
        history = [(fin, dur) for j, (_, fin, dur) in enumerate(ordered) if j != idx]
        pred = predict_duration(history, target_started_at=started_at)
        if not pred.available:
            declined += 1
            continue
        assert pred.low_seconds is not None and pred.high_seconds is not None
        evaluated += 1
        if pred.low_seconds <= actual <= pred.high_seconds:
            hits += 1
    return len(ordered), evaluated, declined, (hits / evaluated if evaluated else 0.0)


def test_format_range_and_single_value_wording() -> None:
    assert format_half_minute(30) == "30s"
    assert format_half_minute(180) == "3m"
    assert format_half_minute(210) == "3m 30s"

    whole = Prediction(low_seconds=60, high_seconds=240, sample=20)
    assert whole.range_text() == "1 to 4 minutes"
    assert whole.summary_text() == "It usually takes 1 to 4 minutes."
    assert whole.basis_text() == "Based on the last 20 passing PR runs, up to the required check."

    half = Prediction(low_seconds=30, high_seconds=210, sample=12)
    assert half.range_text() == "30s to 3m 30s"
    assert half.summary_text() == "It usually takes 30s to 3m 30s."
    assert half.basis_text() == "Based on the last 12 passing PR runs, up to the required check."

    same = predict_duration([(T0 - timedelta(minutes=1), 60.0)] * 8, target_started_at=T0)
    assert same.range_text() == "1m to 1m 30s"


def test_declines_under_five_comparable_runs() -> None:
    history = [_pair(i * 300, 180) for i in range(1, 5)]
    pred = predict_duration(history, target_started_at=T0 + timedelta(hours=1))
    assert pred.low_seconds is None
    assert pred.high_seconds is None
    assert pred.sample == 4
    assert pred.available is False
    assert pred.summary_text() == "No prediction yet"
    assert "4" in (pred.reason or "")


def test_excludes_runs_not_yet_finished_when_target_started() -> None:
    """Regression: runs finishing at or after target start must NEVER leak."""
    target_start = T0 + timedelta(seconds=1000)
    finished_before = [_pair(i * 100, 120) for i in range(1, 6)]
    leaked_overlapping = (T0 + timedelta(seconds=1200), 300.0)
    finished_at_exact_start = (target_start, 200.0)

    pred = predict_duration(
        [*finished_before, leaked_overlapping, finished_at_exact_start],
        target_started_at=target_start,
    )
    assert pred.sample == 5
    assert pred.low_seconds == 120
    assert pred.high_seconds == 150


def test_outward_half_minute_rounding_and_window_cap() -> None:
    # Oldest 5 take 900s (outside the last-20 window); newest 20 span 65..255s -> without 2 at each end, 85..235 -> 60..240.
    old_slow = [_pair(i * 1000, 900) for i in range(1, 6)]
    recent = [_pair(10_000 + i * 400, 65 + i * 10) for i in range(20)]
    non_positive = [(T0 + timedelta(seconds=9000), 0.0), (T0 + timedelta(seconds=9010), -5.0)]
    pred = predict_duration([*old_slow, *recent, *non_positive], target_started_at=T0 + timedelta(hours=12))
    assert pred.sample == PREDICTION_WINDOW
    assert pred.low_seconds == 60
    assert pred.high_seconds == 240
    assert pred.summary_text() == "It usually takes 1 to 4 minutes."
    assert pred.basis_text() == "Based on the last 20 passing PR runs, up to the required check."


def test_exceeded_applies_only_past_upper_end_and_omits_duration() -> None:
    pred = Prediction(low_seconds=60, high_seconds=240, sample=10)
    assert pred.is_exceeded(run_started_at=T0, observed_at=T0 + timedelta(seconds=180)) is False
    assert pred.is_exceeded(run_started_at=T0, observed_at=T0 + timedelta(seconds=240)) is False
    assert pred.is_exceeded(run_started_at=T0, observed_at=T0 + timedelta(seconds=241)) is True
    assert pred.summary_text(exceeded=True) == "Longer than usual"
    assert "4" not in pred.summary_text(exceeded=True)


def test_chronological_replay_declines_first_five_and_covers_range() -> None:
    runs = [
        (T0 + timedelta(seconds=i * 400), T0 + timedelta(seconds=i * 400 + 100 + (i % 4) * 30), 100.0 + (i % 4) * 30)
        for i in range(1, 15)
    ]
    total, evaluated, declined, coverage = _replay_range_coverage(runs)
    assert total == 14
    assert declined == PREDICTION_MIN_SAMPLE
    assert evaluated == 9
    assert coverage == 1.0


def test_fetch_prediction_declines_without_required_gate_names() -> None:
    called = False

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(500)

    client = GitHubActionsClient("o/r", "tok", transport=httpx.MockTransport(handler))
    try:
        pred = fetch_prediction(client, workflow=77, target_started_at=T0 + timedelta(hours=1))
    finally:
        client.close()
    assert called is False
    assert pred.available is False
    assert pred.summary_text() == "No prediction yet"
    assert "gate" in (pred.reason or "")


def test_fetch_prediction_uses_one_graphql_query_and_required_gate_times() -> None:
    target_start = T0 + timedelta(hours=5)
    durations = [75, 110, 140, 175, 200, 225]
    rest_runs = []
    gql_by_node_id = {}
    for idx, dur in enumerate(durations, start=1):
        started = T0 + timedelta(minutes=idx * 20)
        gate_done = started + timedelta(seconds=dur)
        updated = gate_done + timedelta(seconds=90)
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
            ids = json.loads(request.content)["variables"]["ids"]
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
        )
    finally:
        client.close()

    assert calls == {"rest": 1, "graphql": 1}
    assert pred.available is True
    assert pred.sample == 6
    assert pred.low_seconds == 60
    assert pred.high_seconds == 240


def test_fetch_prediction_fails_open_and_timeout_uses_daemon_thread() -> None:
    def failing_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    client = GitHubActionsClient("o/r", "tok", transport=httpx.MockTransport(failing_handler))
    try:
        pred = fetch_prediction(
            client,
            workflow="ci.yml",
            target_started_at=T0 + timedelta(hours=1),
            required_gate_names=("Validation gate",),
        )
    finally:
        client.close()
    assert pred.available is False
    assert pred.reason == "history unavailable"

    release = threading.Event()
    worker_threads: list[threading.Thread] = []

    def blocking_handler(_: httpx.Request) -> httpx.Response:
        worker_threads.append(threading.current_thread())
        release.wait(timeout=2.0)
        return httpx.Response(200, json={"total_count": 0, "workflow_runs": []})

    slow_client = GitHubActionsClient("o/r", "tok", transport=httpx.MockTransport(blocking_handler))
    try:
        timed_out = fetch_prediction(
            slow_client,
            workflow="ci.yml",
            target_started_at=T0 + timedelta(hours=1),
            required_gate_names=("Validation gate",),
            timeout_seconds=0.05,
        )
        assert timed_out.available is False
        assert timed_out.reason == "history fetch timed out"
        assert len(worker_threads) == 1
        assert worker_threads[0].daemon is True
    finally:
        release.set()
        slow_client.close()


def test_the_page_shows_the_prediction_until_the_run_outlasts_it(tmp_path: Path) -> None:
    source = GitHubRunV1(
        id=900,
        name="CI",
        workflow_id=77,
        run_attempt=1,
        event="pull_request",
        status="in_progress",
        conclusion=None,
        created_at=T0,
        run_started_at=T0,
        updated_at=T0,
        head_sha="a" * 40,
    )
    config = ActionConfig(
        repository="o/r",
        github_token="tok",
        api_url="https://api.github.com",
        run_id=900,
        run_attempt=1,
        commit_sha="a" * 40,
        pull_request_number=7,
        gate_selectors=[ActionsJobGateSelectorV1(kind="actions_job", job_name="Validation gate")],
        repository_signals=[],
        extensions={},
        report_output=tmp_path / "r.json",
        markdown_output=tmp_path / "r.md",
        prometheus_output=tmp_path / "r.prom",
        post_sticky=True,
        append_summary=False,
        sticky_phase=StickyPhase.START,
    )
    client = GitHubActionsClient("o/r", "tok")
    try:
        with (
            patch.object(client, "get_run", return_value=source),
            patch(
                "ci_esta.ci_observability.action.fetch_prediction",
                return_value=Prediction(low_seconds=60, high_seconds=240, sample=20),
            ) as mocked_fetch,
            patch.object(client, "upsert_sticky") as upsert,
        ):
            publish_progress(client, config, T0 + timedelta(seconds=15))
            mocked_fetch.assert_called_once_with(
                client,
                workflow=77,
                target_started_at=T0,
                required_gate_names=("Validation gate",),
                exclude_run_id=900,
            )
            body = upsert.call_args.args[2]
            assert "It usually takes 1 to 4 minutes." in body
            assert "Based on the last 20 passing PR runs, up to the required check." in body

            # Scheduled edit strictly past the upper end says it is longer than usual, with no duration.
            publish_progress(client, config, T0 + timedelta(seconds=300))
            late_body = upsert.call_args.args[2]
            assert "CI is taking longer than usual" in late_body
            assert "1 to 4 minutes" not in late_body
    finally:
        client.close()


def _history(durations: Sequence[float], *, checks: Sequence[str] = ("Tests", "Final"), finished: datetime | None = None):
    """GitHub's answer for past passing runs, each with every check in `checks` done after its duration."""
    client = Mock()
    client.runs_created_between.return_value = [GitHubRunV1(
        id=index, node_id=str(index), run_attempt=1, name="CI", head_sha="a" * 40, status="completed", conclusion="success",
        event="pull_request", created_at=T0 - timedelta(minutes=10 + index), updated_at=finished or T0 - timedelta(minutes=1),
    ) for index in range(1, len(durations) + 1)]
    client.graphql.return_value = {"nodes": [{"checkSuite": {"checkRuns": {"nodes": [
        {"name": name, "conclusion": "SUCCESS", "completedAt": (run.created_at + timedelta(seconds=seconds)).isoformat()}
        for name in checks]}}} for run, seconds in zip(client.runs_created_between.return_value, durations, strict=True)]}
    return client


def _predict(client, gates=("Tests", "Final")) -> Prediction:
    return fetch_prediction(client, workflow=77, target_started_at=T0, required_gate_names=gates)


@pytest.mark.parametrize("count", [0, 1, 4])
def test_a_refusal_states_how_many_runs_there_really_were(count: int) -> None:
    assert _predict(_history([65] * count)).reason == f"only {count} comparable finished runs (need 5)"


def test_a_run_without_every_required_check_is_not_evidence_of_how_long_they_take() -> None:
    assert _predict(_history([65] * 5)).available
    assert _predict(_history([65] * 5, checks=["Tests"])).sample == 0


def test_a_run_that_ended_after_this_one_started_is_not_history_yet() -> None:
    assert _predict(_history([65] * 5, finished=T0 + timedelta(seconds=15))).sample == 0


@pytest.mark.parametrize("durations", [
    [10, 11, 12, 13, 14], [60] * 5, [31, 32, 33, 34, 35], [20, 400, 500, 600, 5000], [29, 31] * 10,
    [30 * step + 7 for step in range(1, 21)], [30 * step for step in range(1, 20)], [10, *[70] * 8, 900]])
def test_the_printed_range_holds_at_least_eight_in_ten_of_the_runs_it_names(durations: list[int]) -> None:
    prediction = predict_duration([(T0 - timedelta(minutes=1), seconds) for seconds in durations], target_started_at=T0)
    assert prediction.low_seconds is not None and prediction.high_seconds is not None
    assert sum(prediction.low_seconds <= seconds <= prediction.high_seconds for seconds in durations) >= 0.8 * len(durations)


@pytest.mark.parametrize(("low", "high", "says"), [(0, 30, "up to 30s"), (0, 60, "up to 1 minute"), (0, 150, "up to 2m 30s")])
def test_a_range_that_starts_at_nothing_names_only_its_upper_end(low: int, high: int, says: str) -> None:
    assert Prediction(low_seconds=low, high_seconds=high, sample=5).range_text() == says


def test_a_commit_status_check_has_no_prediction_yet() -> None:
    """History holds job times only: a forecast to the other checks would be shown as one to them all."""
    config = Mock(gate_selectors=[ActionsJobGateSelectorV1(kind="actions_job", job_name="Tests"),
                                  CommitStatusGateSelectorV1(kind="commit_status", context="ci/type-check")])
    source = _history([65]).runs_created_between.return_value[0].model_copy(update={"workflow_id": 77})
    usual = Prediction.model_validate(_usual_time(Mock(), config, source))
    assert usual.basis_text() == "No prediction yet (a commit status is required, and its earlier times are not recorded)."


def test_a_required_check_that_history_cannot_name_is_not_left_out_of_the_forecast_in_silence() -> None:
    config = Mock(gate_selectors=[ActionsJobGateSelectorV1(kind="actions_job", job_name="Tests"),
                                  ActionsJobGateSelectorV1(kind="actions_job", runner_name="runner-b")])
    client = _history([65] * 5, checks=["Tests"])
    source = client.runs_created_between.return_value[0].model_copy(update={"workflow_id": 77, "created_at": T0, "id": 99})
    usual = Prediction.model_validate(_usual_time(client, config, source))
    assert not usual.available and "named by its runner" in usual.basis_text()
