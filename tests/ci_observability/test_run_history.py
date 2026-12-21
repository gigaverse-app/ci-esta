"""`ci-esta runs`: a period's runs with their jobs, what each read costs, and when the cache may answer."""

import json
from datetime import timedelta
from threading import Lock

import httpx
import pytest

from ci_esta import cli
from ci_esta.ci_observability import run_history_cli
from ci_esta.ci_observability.github_limits import SECONDARY_ATTEMPTS, GitHubRateLimitError, MeteredTransport
from ci_esta.ci_observability.run_history import run_node_id
from tests.ci_observability.actions_api import CREATED, REPOSITORY, ActionsApi, job, stamp

SINCE = ["--since", "2026-12-01"]
SECONDARY = {"message": "You have exceeded a secondary rate limit. Please wait a few minutes."}


@pytest.fixture
def api() -> ActionsApi:
    return ActionsApi()


@pytest.fixture
def runs(api, tmp_path, monkeypatch, capsys):
    """Run the real command against the fake API; return its rows and its standard error."""
    monkeypatch.setenv("GH_TOKEN", "test-token")

    def command(*args: str, exit_code: int = 0, transport=api):
        argv = ["--repository", REPOSITORY, "--cache-dir", str(tmp_path / "cache"), *args]
        assert run_history_cli.main(argv, transport=httpx.MockTransport(transport)) == exit_code
        output = capsys.readouterr()
        return [json.loads(line) for line in output.out.splitlines()], output.err

    return command


def id_file(tmp_path, *run_ids: int) -> list[str]:
    path = tmp_path / "ids.txt"
    path.write_text("\n".join(map(str, run_ids)), encoding="utf-8")
    return ["--run-ids", str(path)]


def test_jobs_of_many_runs_take_one_query_per_hundred_runs(api, runs):
    for run_id in range(1, 251):
        api.add(run_id, [job(run_id * 10), job(run_id * 10 + 1, "deploy", "skipped")])
    rows, err = runs(*SINCE)
    assert [row["run"]["id"] for row in rows] == list(range(250, 0, -1))
    assert {len(row["jobs"]) for row in rows} == {2}
    assert api.queries == {"jobs": 3} and len(api.requests) == 3
    assert "250 runs (0 from cache), 500 jobs" in err
    assert "3 REST requests (4321 left); 3 GraphQL queries, 3 points (4321 left)" in err


def test_graphql_and_rest_report_the_same_job_in_the_same_words(api, runs, tmp_path):
    api.add(1, [job(10), job(11, "lint", "failure", steps=120), job(12, "deploy", "skipped"),
                # An action can add a check of its own, such as a test report. Neither API calls it a job that ran.
                job(13, "Test results", steps=0)])
    (fast,), _ = runs(*SINCE, "--steps")
    (full,), _ = runs(*SINCE, "--runners", "--cache-dir", str(tmp_path / "other"))
    rest_only = {"created_at", "labels", "runner_name"}
    assert [{key: value for key, value in item.items() if key not in rest_only} for item in full["jobs"]] == fast["jobs"]
    assert [len(item["steps"]) for item in fast["jobs"]] == [2, 120, 0, 0]
    assert full["jobs"][0]["labels"] == ["linux-8-core"] and full["jobs"][0]["created_at"] == stamp(CREATED)


def test_facts_that_were_not_read_are_absent_rather_than_empty(api, runs):
    api.add(1, [job(10)])
    api.add(2, [job(20), job(21, attempt=2)], attempt=2)
    (rerun, first), _ = runs(*SINCE)
    assert not {"steps", "labels", "runner_name", "created_at"} & first["jobs"][0].keys()
    # GraphQL cannot say which attempt ran a job, so only a run with one attempt states it.
    assert first["jobs"][0]["run_attempt"] == 1
    assert rerun["run"]["run_attempt"] == 2 and "run_attempt" not in rerun["jobs"][0]
    (listed, _), _ = runs(*SINCE, "--no-jobs")
    assert "jobs" not in listed


def test_a_run_with_more_than_a_hundred_jobs_is_complete(api, runs):
    api.add(1, [job(number) for number in range(1000, 1250)])
    api.add(2, [job(20)])
    rows, _ = runs(*SINCE)
    assert [len(row["jobs"]) for row in rows] == [1, 250]
    assert [item["id"] for item in rows[1]["jobs"]] == list(range(1000, 1250))
    assert api.queries == {"jobs": 3}


def test_steps_are_asked_only_about_jobs_that_ran(api, runs):
    api.add(1, [job(number, conclusion="skipped") for number in range(100, 160)] + [job(number) for number in range(60)])
    (row,), _ = runs(*SINCE, "--steps")
    assert [len(item["steps"]) for item in row["jobs"]] == [0] * 60 + [2] * 60
    assert api.queries["steps"] == 2


def test_a_query_github_stops_is_repeated_in_smaller_batches(api, runs):
    for run_id in range(1, 81):
        api.add(run_id, [job(run_id)])
    api.slow_above = 20
    rows, _ = runs(*SINCE)
    assert [row["jobs"][0]["id"] for row in rows] == [row["run"]["id"] for row in rows] == list(range(80, 0, -1))
    assert api.batches == [80, 40, 20, 20, 40, 20, 20]


def test_a_period_with_more_runs_than_one_listing_serves_is_complete(api, runs):
    for run_id in range(1, 2301):
        # Several runs per second, so windows meet inside one second.
        api.add(run_id, [], created=CREATED + timedelta(seconds=run_id // 7))
    rows, _ = runs(*SINCE, "--no-jobs")
    assert [row["run"]["id"] for row in rows] == list(range(2300, 0, -1))
    assert len(api.requests) <= 25
    api.requests.clear()
    assert len(runs(*SINCE, "--no-jobs", "--limit", "150")[0]) == 150
    assert len(api.requests) == 2


def test_finished_runs_are_read_once_and_a_richer_read_serves_a_plainer_one(api, runs):
    api.add(1, [job(10)])
    api.add(2, [job(20, conclusion=None)], status="in_progress", conclusion=None)
    first, _ = runs(*SINCE)
    again, err = runs(*SINCE)
    assert again == first and "(1 from cache)" in err
    assert api.batches == [2, 1], "only the unfinished run is read again"
    assert "(0 from cache)" in runs(*SINCE, "--steps")[1], "cached jobs without steps cannot answer --steps"
    spent = dict(api.queries)
    api.runs.pop(2)
    assert "(1 from cache)" in runs(*SINCE)[1]
    assert api.queries == spent


@pytest.mark.parametrize("by_id", [False, True], ids=["listing", "run-ids"])
def test_a_rerun_replaces_the_cached_jobs(api, runs, tmp_path, by_id):
    selection = id_file(tmp_path, 1) if by_id else SINCE
    api.add(1, [job(10, conclusion="failure")], conclusion="failure")
    assert [item["id"] for item in runs(*selection)[0][0]["jobs"]] == [10]
    api.add(1, [job(10, conclusion="failure"), job(11)], attempt=2)
    (row,), err = runs(*selection)
    assert [item["id"] for item in row["jobs"]] == [10, 11] and row["run"]["conclusion"] == "success"
    assert "(0 from cache)" in err


def test_a_rerun_that_starts_while_its_run_is_read_is_not_cached(api, runs):
    api.add(1, [job(10), job(11, conclusion=None)])
    runs(*SINCE)
    api.jobs[1][1] = job(11)
    assert runs(*SINCE)[0][0]["jobs"][1]["conclusion"] == "success"


@pytest.mark.parametrize("damage", ["", '{"version":1,"updated_at":"2026', '{"version":2,"jobs":[]}'])
def test_a_damaged_cache_file_is_read_again(api, runs, tmp_path, damage):
    api.add(1, [job(10)])
    first, _ = runs(*SINCE)
    (saved,) = (tmp_path / "cache").rglob("*.json")
    saved.write_text(damage, encoding="utf-8")
    assert runs(*SINCE)[0] == first
    assert "(1 from cache)" in runs(*SINCE)[1]


def test_run_ids_report_missing_runs_and_keep_their_order(api, runs, tmp_path):
    for run_id in (1, 2, 3):
        api.add(run_id, [job(run_id * 10)])
    rows, err = runs(*id_file(tmp_path, 3, 404, 1, 3))
    assert [row["run"]["id"] for row in rows] == [3, 1]
    assert "1 not found" in err
    assert (rows[0]["run"]["path"], rows[0]["run"]["conclusion"]) == (".github/workflows/ci.yml", "success")
    assert "run_attempt" not in rows[0]["run"], "GraphQL does not say how often a run was attempted"
    assert api.requests == []


def test_run_ids_fall_back_to_rest_when_github_changes_its_id_format(api, runs, tmp_path):
    api.add(1, [job(10)])
    api.runs[1]["node_id"] = "WFR_new_format"
    rows, err = runs(*id_file(tmp_path, 1, 404), "--no-jobs")
    assert [row["run"]["id"] for row in rows] == [1]
    assert "asking REST instead, 2 requests" in err
    (row,), _ = runs(*id_file(tmp_path, 1))
    assert row["jobs"][0]["id"] == 10


def test_runner_details_state_their_rest_cost_before_spending_it(api, runs, tmp_path):
    for run_id in (1, 2, 3):
        api.add(run_id, [job(run_id * 10)])
    _, err = runs(*id_file(tmp_path, 1, 2), "--runners")
    assert "--runners will make at least 2 REST requests" in err
    assert sorted(api.requests) == [f"/repos/{REPOSITORY}/actions/runs/{run_id}/jobs" for run_id in (1, 2)]
    assert "REST requests" not in runs(*id_file(tmp_path, 1, 2), "--runners")[1].splitlines()[0]


def test_an_exhausted_allowance_names_its_reset_and_the_next_run_resumes(api, runs):
    for run_id in range(1, 121):
        api.add(run_id, [job(run_id)])

    def limited(request):
        if api.queries["steps"] == 2:  # Enough for the first 100 runs.
            return httpx.Response(200, headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "1796126400"},
                                  json={"errors": [{"type": "RATE_LIMITED", "message": "API rate limit exceeded"}]})
        return api(request)

    rows, err = runs(*SINCE, "--steps", exit_code=1, transport=limited)
    assert rows == []
    assert "hourly GitHub GraphQL allowance is used up; it refills at 12:00 UTC" in err
    assert "the same command continues from there" in err
    api.queries.clear()
    rows, err = runs(*SINCE, "--steps")
    assert len(rows) == 120 and "(100 from cache)" in err


class Clock:
    """Time that passes only while something sleeps."""

    def __init__(self) -> None:
        self.now = 0.0
        self.lock = Lock()

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        with self.lock:
            self.now += seconds


def metered(respond, notes: list[str], clock: Clock) -> httpx.Client:
    transport = MeteredTransport(httpx.MockTransport(respond), notify=notes.append, sleep=clock.sleep, clock=clock)
    return httpx.Client(transport=transport, base_url="https://api.github.test")


@pytest.mark.parametrize("path, status, body, headers, waited", [
    ("/user", 403, SECONDARY, {"retry-after": "30"}, 30),
    ("/user", 429, SECONDARY, {}, 60),
    ("/graphql", 403, SECONDARY, {"retry-after": "30"}, 30),
    ("/graphql", 200, {"errors": [SECONDARY]}, {}, 60),
])
def test_a_secondary_limit_is_waited_out(path, status, body, headers, waited):
    answers = iter([httpx.Response(status, json=body, headers=headers), httpx.Response(200, json={"data": {}})])
    notes, clock = [], Clock()
    with metered(lambda request: next(answers), notes, clock) as client:
        assert client.post(path, json={"query": "{}"}).json() == {"data": {}}
    assert clock.now == waited and len(notes) == 1


def test_the_lowest_allowance_seen_is_reported():
    answers = iter("1360 4814 1355".split())
    transport = MeteredTransport(httpx.MockTransport(
        lambda request: httpx.Response(200, headers={"x-ratelimit-remaining": next(answers)}, json={"data": {}})))
    with httpx.Client(transport=transport, base_url="https://api.github.test") as client:
        for expected in (1360, 1360, 1355):
            client.post("/graphql")
            assert transport.remaining == {"graphql": expected}


def test_a_secondary_limit_that_never_lifts_stops_the_command():
    seen = []

    def refuse(request):
        seen.append(request)
        return httpx.Response(403, json=SECONDARY)

    clock = Clock()
    with metered(refuse, [], clock) as client, pytest.raises(GitHubRateLimitError, match="--concurrency"):
        client.get("/user")
    assert len(seen) == SECONDARY_ATTEMPTS and clock.now == 60 + 120 + 240 + 480


@pytest.mark.parametrize("path", ["/user", "/graphql"])
def test_ordinary_refusals_and_partial_answers_are_not_rate_limits(path):
    answer = httpx.Response(403, json={"message": "Resource not accessible"}, headers={"x-ratelimit-remaining": "10"})
    if path == "/graphql":
        answer = httpx.Response(200, json={"data": {"title": "secondary rate limit"}, "errors": [{"type": "NOT_FOUND"}]})
    clock = Clock()
    with metered(lambda request: answer, [], clock) as client:
        assert client.post(path, json={}).status_code == answer.status_code
    assert clock.now == 0


@pytest.mark.parametrize("repository_id, run_id, node_id", [
    (8514, 50917401504, "WFR_kwLNIULPAAAAC9rp46A"),
    (4164482, 50908402079, "WFR_kwLOAD-Lgs8AAAAL2mCRnw"),
], ids=["small repository id", "large repository id"])
def test_run_ids_match_ones_github_issued(repository_id, run_id, node_id):
    assert run_node_id(repository_id, run_id) == node_id


def test_the_command_is_reachable_and_rejects_contradictions(monkeypatch, capsys):
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert cli.main(["runs", "--repository", REPOSITORY]) == 2
    assert "ci-esta runs: no GitHub token" in capsys.readouterr().err
    for contradiction in (["--run-ids", "-", "--branch", "main"], ["--since", "yesterday"], ["--steps", "--runners"]):
        with pytest.raises(SystemExit) as stopped:
            cli.main(["runs", "--repository", REPOSITORY, *contradiction])
        assert stopped.value.code == 2
