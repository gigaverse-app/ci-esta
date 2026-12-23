import json
from datetime import datetime, timezone

import httpx
import pytest

from ci_esta.ci_observability.github import GitHubActionsClient
from ci_esta.ci_observability.models import StickySnapshotV1
from ci_esta.ci_observability.report import sticky_marker

MARKER = sticky_marker("CI")
AUTHOR = {"id": 42, "login": "github-actions[bot]", "type": "Bot"}


def body(run, **snapshot_fields):
    snapshot = StickySnapshotV1.model_validate({
        "run_id": run, "run_attempt": 1, "completed_gates": 1,
        "observed_at": datetime(2026, 10, 23, tzinfo=timezone.utc), **snapshot_fields})
    return "\n".join([f"report {run}", MARKER, *snapshot.markers()]), snapshot


class Comments:
    """Mutable REST boundary; the production publisher owns every publication decision."""
    def __init__(self, *comments, rival=None, fail_patch=False, author=AUTHOR, late=None):
        self.comments = {comment["id"]: comment for comment in comments}
        self.rival = rival
        self.fail_patch = fail_patch
        self.author = author
        self.late = late  #: What another writer's edit leaves behind right after ours.

    def request(self, request):
        if request.url.path == "/user":
            return httpx.Response(200, json=self.author)
        if request.method == "GET" and (found := request.url.path.rsplit("/", 1)[1]).isdigit():
            return httpx.Response(200, json=self.comments[int(found)])
        if request.method == "GET":
            return httpx.Response(200, json=list(self.comments.values()))
        if request.method == "POST":
            created = {"id": 10, "user": self.author, **json.loads(request.content)}
            self.comments[10] = created
            if self.rival is not None:
                self.comments[self.rival["id"]] = self.rival
            return httpx.Response(201, json=created)
        identifier = int(request.url.path.rsplit("/", 1)[1])
        if request.method == "PATCH":
            if self.fail_patch:
                return httpx.Response(503)
            self.comments[identifier].update(json.loads(request.content))
            if self.late is not None:
                self.comments[identifier]["body"], self.late = self.late, None
            return httpx.Response(200, json=self.comments[identifier])
        assert request.method == "DELETE"
        self.comments.pop(identifier, None)
        return httpx.Response(204)

    def publish(self, run, **snapshot_fields):
        client = GitHubActionsClient("example/repo", "token", transport=httpx.MockTransport(self.request))
        try:
            content, snapshot = body(run, **snapshot_fields)
            return client.upsert_sticky(7, MARKER, content, snapshot)
        finally:
            client.close()


def comment(identifier, run, **changes):
    return {"id": identifier, "body": body(run)[0], "user": AUTHOR, **changes}


def test_duplicates_preserve_oldest_permalink_and_newest_report():
    api = Comments(comment(1, 100), comment(2, 300))
    assert api.publish(200) == 1
    assert list(api.comments) == [1]
    assert api.comments[1]["body"] == body(300)[0]


def test_concurrent_first_create_is_reconciled_after_publication():
    api = Comments(rival=comment(9, 300))
    assert api.publish(200) == 9
    assert list(api.comments) == [9]
    assert api.comments[9]["body"] == body(300)[0]


def test_other_keys_and_human_quotes_are_preserved():
    other = comment(2, 100, body=body(100)[0].replace(MARKER, sticky_marker("Other")))
    human = comment(3, 100, user={"id": 99, "login": "reviewer", "type": "User"})
    api = Comments(comment(1, 100), other, human)
    api.publish(200)
    assert api.comments[2] == other
    assert api.comments[3] == human
    assert api.comments[1]["body"] == body(200)[0]


def test_failed_repair_preserves_both_original_reports():
    api = Comments(comment(1, 100), comment(2, 300), fail_patch=True)
    with pytest.raises(httpx.HTTPStatusError):
        api.publish(200)
    assert len(api.comments) == 2
    assert api.comments[2]["body"] == body(300)[0]


def test_user_token_updates_its_own_sticky_without_editing_another_humans_quote():
    author = {"id": 123, "type": "User"}
    quote = comment(1, 100, user={"id": 999, "type": "User"})
    api = Comments(quote, author=author)
    identifier = api.publish(200)
    assert api.publish(300) == identifier
    assert len(api.comments) == 2
    assert api.comments[1] == quote
    assert api.comments[identifier]["body"] == body(300)[0]


@pytest.mark.parametrize("prior_gates", [None, ("actions_job:Validation gate", "actions_job:test", "actions_job:checks", "actions_job:run-maestro-es5")])
def test_new_gate_configuration_replaces_stale_report_without_changing_permalink(prior_gates):
    previous = body(100, completed_gates=4, gate_identities=prior_gates)[0]
    api = Comments(comment(1, 100, body=previous))
    current = {"gate_identities": ("actions_job:Validation gate",),
               "observed_at": datetime(2026, 10, 24, tzinfo=timezone.utc)}
    assert api.publish(100, **current) == 1
    assert api.comments[1]["body"] == body(100, **current)[0]
    assert list(api.comments) == [1]


@pytest.mark.parametrize("replacement", [
    {"gate_identities": ("actions_job:Validation gate",), "completed_gates": 0,
     "observed_at": datetime(2026, 10, 25, tzinfo=timezone.utc)},
    {"gate_identities": ("actions_job:old gate",), "completed_gates": 4},
    {"gate_identities": None, "completed_gates": 4,
     "observed_at": datetime(2026, 10, 25, tzinfo=timezone.utc)},
])
def test_partial_stale_or_legacy_observer_cannot_replace_current_gate_report(replacement):
    previous = body(100, gate_identities=("actions_job:Validation gate",),
                    observed_at=datetime(2026, 10, 24, tzinfo=timezone.utc))[0]
    api = Comments(comment(1, 100, body=previous))
    assert api.publish(100, **replacement) == 1
    assert api.comments[1]["body"] == previous


@pytest.mark.parametrize("run,attempt", [(99, 9), (100, 0)])
def test_changed_gate_configuration_cannot_rewind_the_source_run_or_attempt(run, attempt):
    previous = body(100, gate_identities=("actions_job:Validation gate",))[0]
    api = Comments(comment(1, 100, body=previous))
    api.publish(run, run_attempt=attempt, gate_identities=("actions_job:older gate",), completed_gates=4,
                observed_at=datetime(2026, 10, 25, tzinfo=timezone.utc))
    assert api.comments[1]["body"] == previous


def test_phase_precedes_count_configuration_and_time_but_yields_to_a_new_attempt_or_run():
    api = Comments()
    late = {"completed_gates": 6, "observed_at": datetime(2026, 10, 25, tzinfo=timezone.utc),
            "gate_identities": ("actions_job:old gate",)}
    assert api.publish(100, phase="start", **late) == 10
    assert api.publish(100, phase="plan") == 10
    api.publish(100, phase="start", **late)
    assert api.comments[10]["body"] == body(100, phase="plan")[0]
    api.publish(100, completed_gates=0)
    api.publish(100, phase="plan", **late)
    assert api.comments[10]["body"] == body(100, completed_gates=0)[0]
    api.publish(100, run_attempt=2, phase="start")
    api.publish(100, **late)
    assert api.comments[10]["body"] == body(100, run_attempt=2, phase="start")[0]
    api.publish(101, phase="start")
    api.publish(100, run_attempt=2, **late)
    assert list(api.comments) == [10] and api.comments[10]["body"] == body(101, phase="start")[0]


def test_an_older_page_that_lands_on_top_of_a_newer_one_is_replaced_once():
    plan, finish = body(100, phase="plan")[0], body(100)[0]
    api = Comments(comment(1, 100, body=body(100, phase="start")[0]), late=plan)
    api.publish(100)
    assert api.comments[1]["body"] == finish
    # A newer page that lands on top of an older one stays.
    api = Comments(comment(1, 100, body=body(100, phase="start")[0]), late=finish)
    api.publish(100, phase="plan")
    assert api.comments[1]["body"] == finish


def test_legacy_marker_is_terminal_and_snapshot_json_keeps_the_old_strict_schema():
    old = body(100)[0].rsplit("\n", 1)[0]
    api = Comments(comment(1, 100, body=old))
    api.publish(100, phase="plan")
    assert api.comments[1]["body"] == old
    assert set(json.loads(body(101, phase="start")[1].model_dump_json())) == {
        "run_id", "run_attempt", "observed_at", "completed_gates", "gate_identities",
    }


@pytest.mark.parametrize("condition", ["pushed", "rerun", "completed", "live", "finished"])
def test_write_boundary_rechecks_pr_and_current_attempt_before_creating_sticky(condition):
    api = Comments()
    content, snapshot = body(100, phase="finished" if condition == "finished" else "plan")
    stamp = snapshot.observed_at.isoformat()
    head = "a" * 40

    def request(route):
        if route.url.path.endswith("/actions/runs/100"):
            return httpx.Response(200, json={
                "id": 100, "name": "CI", "run_attempt": 2 if condition == "rerun" else 1,
                "head_sha": head, "created_at": stamp, "status": "completed" if condition in ("completed", "finished") else "in_progress",
            })
        if route.url.path.endswith("/pulls/7"):
            ref = {"sha": "b" * 40 if condition == "pushed" else head, "ref": "topic", "repo": None}
            return httpx.Response(200, json={"number": 7, "head": ref, "base": ref, "updated_at": stamp})
        return api.request(route)

    client = GitHubActionsClient("example/repo", "token", transport=httpx.MockTransport(request))
    try:
        identifier = client.upsert_sticky(7, MARKER, content, snapshot, head_sha=head)
        assert identifier == (10 if condition in ("live", "finished") else None)
        assert len(api.comments) == int(condition in ("live", "finished"))
    finally:
        client.close()
