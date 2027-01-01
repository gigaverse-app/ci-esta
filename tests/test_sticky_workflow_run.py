from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from ci_esta.ci_observability.action import ActionConfig, run
from ci_esta.ci_observability.github import GitHubActionsClient
from ci_esta.ci_observability.models import (
    ActionsJobGateSelectorV1,
    GateKind,
    StickyPhase,
)
from ci_esta.ci_observability.report import STICKY_MARKER

REPO = "example/app"
TOKEN = "test-token"
API_URL = "https://api.github.test"
RUN_ID = 10420001
RUN_ATTEMPT = 1
PR_NUMBER = 88
COMMENT_ID = 900001234
HEAD_SHA = "a" * 40
OTHER_SHA = "b" * 40
BRANCH = "feat/ci-optimizations"
CREATED_AT = datetime(2027, 1, 1, 22, 22, 22, tzinfo=timezone.utc)
STARTED_AT = datetime(2027, 1, 1, 22, 22, 25, tzinfo=timezone.utc)
COMPLETED_AT = datetime(2027, 1, 1, 22, 27, 15, tzinfo=timezone.utc)
OBSERVED_AT = datetime(2027, 1, 1, 22, 27, 25, tzinfo=timezone.utc)
BOT_AUTHOR = {"id": 41898282, "login": "github-actions[bot]", "type": "Bot"}


def _start_comment_body(*, run_id: int = RUN_ID, attempt: int = RUN_ATTEMPT, head_sha: str = HEAD_SHA) -> str:
    snapshot = json.dumps(
        {
            "run_id": run_id,
            "run_attempt": attempt,
            "completed_gates": 0,
            "observed_at": (CREATED_AT + timedelta(seconds=9)).isoformat().replace("+00:00", "Z"),
            "gate_identities": [],
        },
        separators=(",", ":"),
    )
    return "\n".join(
        [
            "<h3>CI is running. It usually takes 1m 30s to 4m 30s.</h3>",
            f"<sub>The full report replaces this when CI finishes. · CI · run {run_id}, attempt {attempt} · <code>{head_sha[:7]}</code></sub>",
            f"<!-- ci-observability-snapshot {snapshot} -->",
            "<!-- ci-observability-phase start -->",
            STICKY_MARKER,
        ]
    )


def _jobs_payload(*, include_pr_evidence: bool, status: str = "completed", conclusion: str | None = "success") -> list[dict[str, Any]]:
    plan_steps: list[dict[str, Any]] = [
        {
            "number": 1,
            "name": "Set up job",
            "status": "completed",
            "conclusion": "success",
            "started_at": STARTED_AT.isoformat(),
            "completed_at": (STARTED_AT + timedelta(seconds=3)).isoformat(),
        }
    ]
    if include_pr_evidence:
        plan_steps.append(
            {
                "number": 2,
                "name": f"PR evidence #{PR_NUMBER} head {HEAD_SHA}",
                "status": "completed",
                "conclusion": "success",
                "started_at": (STARTED_AT + timedelta(seconds=3)).isoformat(),
                "completed_at": (STARTED_AT + timedelta(seconds=4)).isoformat(),
            }
        )
    return [
        {
            "id": 164772360521,
            "name": "Plan affected checks",
            "run_attempt": RUN_ATTEMPT,
            "status": "completed",
            "conclusion": "success",
            "created_at": CREATED_AT.isoformat(),
            "started_at": STARTED_AT.isoformat(),
            "completed_at": (STARTED_AT + timedelta(seconds=23)).isoformat(),
            "labels": ["ubuntu-latest"],
            "runner_name": "GitHub Actions 1",
            "steps": plan_steps,
        },
        {
            "id": 164774119483,
            "name": "CI passed",
            "run_attempt": RUN_ATTEMPT,
            "status": status,
            "conclusion": conclusion,
            "created_at": (COMPLETED_AT - timedelta(seconds=5)).isoformat(),
            "started_at": (COMPLETED_AT - timedelta(seconds=3)).isoformat(),
            "completed_at": COMPLETED_AT.isoformat() if status == "completed" else None,
            "labels": ["ubuntu-latest"],
            "runner_name": "GitHub Actions 2",
            "steps": [],
        },
    ]


class FakeGitHubServer:
    """In-memory GitHub REST/GraphQL transport exercising the real GitHubActionsClient."""

    def __init__(
        self,
        *,
        run_event: str = "pull_request",
        run_status: str = "completed",
        run_conclusion: str | None = "success",
        head_branch: str = BRANCH,
        head_sha: str = HEAD_SHA,
        run_pull_requests: list[dict[str, Any]] | None = None,
        jobs: list[dict[str, Any]] | None = None,
        commit_pulls: list[dict[str, Any]] | None = None,
        commit_pulls_status: int = 200,
        pr_head_sha: str = HEAD_SHA,
        pr_state: str = "open",
        comments: dict[int, dict[str, Any]] | None = None,
        comment_write_status: int | None = None,
        repository_id: int = 1001,
        head_repository_id: int = 1001,
    ) -> None:
        self.run_event = run_event
        self.run_status = run_status
        self.run_conclusion = run_conclusion
        self.head_branch = head_branch
        self.head_sha = head_sha
        self.run_pull_requests = run_pull_requests or []
        self.jobs = jobs if jobs is not None else _jobs_payload(include_pr_evidence=False)
        self.commit_pulls = commit_pulls or []
        self.commit_pulls_status = commit_pulls_status
        self.pr_head_sha = pr_head_sha
        self.pr_state = pr_state
        self.comments: dict[int, dict[str, Any]] = dict(comments or {})
        self.comment_write_status = comment_write_status
        self.repository_id = repository_id
        self.head_repository_id = head_repository_id
        self.next_comment_id = max(self.comments, default=1000) + 1
        self.requests: list[tuple[str, str]] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((request.method, path))

        if path == f"/repos/{REPO}/actions/runs/{RUN_ID}":
            return httpx.Response(
                200,
                json={
                    "id": RUN_ID,
                    "name": "CI",
                    "workflow_id": 7001,
                    "run_attempt": RUN_ATTEMPT,
                    "event": self.run_event,
                    "status": self.run_status,
                    "conclusion": self.run_conclusion,
                    "created_at": CREATED_AT.isoformat(),
                    "run_started_at": STARTED_AT.isoformat(),
                    "updated_at": COMPLETED_AT.isoformat(),
                    "head_branch": self.head_branch,
                    "head_sha": self.head_sha,
                    "path": ".github/workflows/ci.yml",
                    "repository": {"id": self.repository_id, "private": False},
                    "head_repository": {"id": self.head_repository_id, "private": False},
                    "pull_requests": self.run_pull_requests,
                },
            )
        if path.startswith(f"/repos/{REPO}/actions/runs/{RUN_ID}") and path.endswith("/jobs"):
            return httpx.Response(200, json={"total_count": len(self.jobs), "jobs": self.jobs})
        if path == f"/repos/{REPO}/actions/runs/{RUN_ID}/artifacts":
            return httpx.Response(200, json={"total_count": 0, "artifacts": []})
        if path == f"/repos/{REPO}/actions/workflows/7001/runs":
            return httpx.Response(200, json={"total_count": 0, "workflow_runs": []})
        if path == f"/repos/{REPO}/commits/{self.head_sha}/pulls":
            if self.commit_pulls_status != 200:
                return httpx.Response(self.commit_pulls_status, json={"message": "Resource not accessible by integration"})
            return httpx.Response(200, json=self.commit_pulls)
        if path == f"/repos/{REPO}/pulls/{PR_NUMBER}":
            return httpx.Response(
                200,
                json={
                    "number": PR_NUMBER,
                    "state": self.pr_state,
                    "updated_at": COMPLETED_AT.isoformat(),
                    "head": {"ref": self.head_branch, "sha": self.pr_head_sha, "repo": {"full_name": REPO}},
                    "base": {"ref": "main", "sha": "0" * 40, "repo": {"full_name": REPO}},
                },
            )
        if path == f"/repos/{REPO}/issues/{PR_NUMBER}/comments":
            if request.method == "GET":
                return httpx.Response(200, json=list(self.comments.values()))
            if self.comment_write_status is not None:
                return httpx.Response(self.comment_write_status, json={"message": "Resource not accessible by integration"})
            created = {"id": self.next_comment_id, "user": BOT_AUTHOR, **json.loads(request.content)}
            self.comments[self.next_comment_id] = created
            self.next_comment_id += 1
            return httpx.Response(201, json=created)
        if path.startswith(f"/repos/{REPO}/issues/comments/"):
            comment_id = int(path.rsplit("/", 1)[1])
            if request.method == "GET":
                return httpx.Response(200, json=self.comments[comment_id])
            if request.method == "PATCH":
                if self.comment_write_status is not None:
                    return httpx.Response(self.comment_write_status, json={"message": "Resource not accessible by integration"})
                self.comments[comment_id].update(json.loads(request.content))
                return httpx.Response(200, json=self.comments[comment_id])
            if request.method == "DELETE":
                self.comments.pop(comment_id, None)
                return httpx.Response(204)
        if path == "/user":
            return httpx.Response(403, json={"message": "Resource not accessible by integration"})
        raise AssertionError(f"Unexpected HTTP request: {request.method} {request.url}")


def _config(
    tmp_path: Path,
    *,
    pull_request_number: int | None = None,
    post_sticky: bool = True,
    sticky_phase: StickyPhase | None = None,
    sticky_key: str = "",
) -> ActionConfig:
    return ActionConfig(
        repository=REPO,
        github_token=TOKEN,
        api_url=API_URL,
        run_id=RUN_ID,
        run_attempt=RUN_ATTEMPT,
        commit_sha=HEAD_SHA,
        pull_request_number=pull_request_number,
        gate_selectors=[ActionsJobGateSelectorV1(kind=GateKind.ACTIONS_JOB, job_name="CI passed")],
        repository_signals=[],
        extensions={},
        report_output=tmp_path / "ci-observability.json",
        markdown_output=tmp_path / "ci-observability.md",
        prometheus_output=tmp_path / "ci-observability.prom",
        post_sticky=post_sticky,
        append_summary=False,
        sticky_phase=sticky_phase,
        sticky_key=sticky_key,
    )


def _run_against(server: FakeGitHubServer, config: ActionConfig, observed_at: datetime = OBSERVED_AT) -> int:
    real_init = GitHubActionsClient.__init__

    def init_with_mock_transport(self: GitHubActionsClient, *args: Any, **kwargs: Any) -> None:
        kwargs["transport"] = httpx.MockTransport(server.handler)
        real_init(self, *args, **kwargs)

    with patch.object(GitHubActionsClient, "__init__", init_with_mock_transport):
        return run(config, observed_at)


def test_completed_workflow_run_resolves_pr_from_evidence_marker_when_run_pull_requests_empty(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    workflow_run:completed omits pull_requests ([]), so INPUT_PULL_REQUEST_NUMBER is empty,
    while the observed run carries the 'PR evidence #88' step marker. The completed report
    must resolve PR #88 and replace the 'start' comment in place.
    """
    server = FakeGitHubServer(
        run_event="pull_request",
        run_pull_requests=[],
        jobs=_jobs_payload(include_pr_evidence=True),
        comments={COMMENT_ID: {"id": COMMENT_ID, "user": BOT_AUTHOR, "body": _start_comment_body()}},
    )

    assert _run_against(server, _config(tmp_path, pull_request_number=None)) == 0

    assert list(server.comments) == [COMMENT_ID]
    updated_body = server.comments[COMMENT_ID]["body"]
    assert "CI is running" not in updated_body
    assert "Passed in" in updated_body
    assert "<!-- ci-observability-phase finished -->" in updated_body
    assert STICKY_MARKER in updated_body
    assert not any(path.endswith("/pulls") for _, path in server.requests)
    report = json.loads((tmp_path / "ci-observability.json").read_text())
    assert report["provenance"]["pull_request_number"] == PR_NUMBER
    assert "::warning::" not in capsys.readouterr().out


def test_completed_workflow_run_resolves_pr_from_run_metadata_when_input_omitted(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """workflow_run:completed with empty pull-request-number resolves directly from run.pull_requests."""
    server = FakeGitHubServer(
        run_event="pull_request",
        run_pull_requests=[{"number": PR_NUMBER}],
        jobs=_jobs_payload(include_pr_evidence=False),
        comments={COMMENT_ID: {"id": COMMENT_ID, "user": BOT_AUTHOR, "body": _start_comment_body()}},
    )

    assert _run_against(server, _config(tmp_path, pull_request_number=None)) == 0

    assert list(server.comments) == [COMMENT_ID]
    updated_body = server.comments[COMMENT_ID]["body"]
    assert "CI is running" not in updated_body
    assert "Passed in" in updated_body
    assert "<!-- ci-observability-phase finished -->" in updated_body
    assert not any(path.endswith("/pulls") for _, path in server.requests)
    assert "::warning::" not in capsys.readouterr().out


@pytest.mark.parametrize("pr_state", ["open", "closed"], ids=["open-pr", "auto-merged-pr"])
def test_completed_workflow_run_falls_back_to_commit_pulls_and_filters_to_exact_head_sha(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    pr_state: str,
) -> None:
    """
    When both workflow_run.pull_requests and PR evidence markers are absent, commit-to-PR lookup
    resolves PR #88 (even if auto-merged right before observer execution) and ignores stacked PRs
    whose head SHA differs.
    """
    server = FakeGitHubServer(
        run_event="pull_request",
        run_pull_requests=[],
        jobs=_jobs_payload(include_pr_evidence=False),
        pr_state=pr_state,
        commit_pulls=[
            {"number": PR_NUMBER, "state": pr_state, "head": {"ref": BRANCH, "sha": HEAD_SHA}},
            {"number": PR_NUMBER + 1, "state": "open", "head": {"ref": "stacked-pr", "sha": OTHER_SHA}},
        ],
        comments={COMMENT_ID: {"id": COMMENT_ID, "user": BOT_AUTHOR, "body": _start_comment_body()}},
    )

    assert _run_against(server, _config(tmp_path, pull_request_number=None)) == 0

    assert list(server.comments) == [COMMENT_ID]
    updated_body = server.comments[COMMENT_ID]["body"]
    assert "CI is running" not in updated_body
    assert "Passed in" in updated_body
    assert "<!-- ci-observability-phase finished -->" in updated_body
    assert ("GET", f"/repos/{REPO}/commits/{HEAD_SHA}/pulls") in server.requests
    report = json.loads((tmp_path / "ci-observability.json").read_text())
    assert report["provenance"]["pull_request_number"] == PR_NUMBER
    assert "::warning::" not in capsys.readouterr().out


def test_start_then_completed_end_to_end_replaces_sticky_in_place_without_explicit_pr_number(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Full start -> completed lifecycle when both observer jobs omit pull-request-number (or pass 'null')
    and run.pull_requests is empty: start creates the sticky, completed replaces it in place.
    """
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("GITHUB_API_URL", API_URL)
    monkeypatch.setenv("INPUT_GITHUB_TOKEN", TOKEN)
    monkeypatch.setenv("INPUT_RUN_ID", str(RUN_ID))
    monkeypatch.setenv("INPUT_RUN_ATTEMPT", str(RUN_ATTEMPT))
    monkeypatch.setenv("INPUT_COMMIT_SHA", HEAD_SHA)
    monkeypatch.setenv("INPUT_PULL_REQUEST_NUMBER", "null")
    monkeypatch.setenv("INPUT_REQUIRED_GATES_JSON", '[{"kind":"actions_job","job_name":"CI passed"}]')
    monkeypatch.setenv("INPUT_REPORT_OUTPUT", str(tmp_path / "ci-observability.json"))
    monkeypatch.setenv("INPUT_MARKDOWN_OUTPUT", str(tmp_path / "ci-observability.md"))
    monkeypatch.setenv("INPUT_PROMETHEUS_OUTPUT", str(tmp_path / "ci-observability.prom"))
    monkeypatch.setenv("INPUT_POST_STICKY", "true")
    monkeypatch.setenv("INPUT_APPEND_SUMMARY", "false")
    monkeypatch.setenv("INPUT_STICKY_PHASE", "start")

    start_config = ActionConfig.from_environment()
    assert start_config.pull_request_number is None

    server = FakeGitHubServer(
        run_event="pull_request",
        run_status="in_progress",
        run_conclusion=None,
        run_pull_requests=[],
        jobs=_jobs_payload(include_pr_evidence=False, status="in_progress", conclusion=None),
        commit_pulls=[{"number": PR_NUMBER, "state": "open", "head": {"ref": BRANCH, "sha": HEAD_SHA}}],
    )

    assert _run_against(server, start_config, observed_at=CREATED_AT + timedelta(seconds=9)) == 0
    assert len(server.comments) == 1
    created_id = next(iter(server.comments))
    assert "CI is running" in server.comments[created_id]["body"]
    assert "<!-- ci-observability-phase start -->" in server.comments[created_id]["body"]

    # Now CI completes and the completed observer runs with empty INPUT_PULL_REQUEST_NUMBER.
    monkeypatch.setenv("INPUT_PULL_REQUEST_NUMBER", "")
    monkeypatch.setenv("INPUT_STICKY_PHASE", "")
    completed_config = ActionConfig.from_environment()
    server.run_status = "completed"
    server.run_conclusion = "success"
    server.jobs = _jobs_payload(include_pr_evidence=True, status="completed", conclusion="success")

    assert _run_against(server, completed_config, observed_at=OBSERVED_AT) == 0
    assert list(server.comments) == [created_id]
    final_body = server.comments[created_id]["body"]
    assert "CI is running" not in final_body
    assert "Passed in" in final_body
    assert "<!-- ci-observability-phase finished -->" in final_body


def test_negative_control_push_to_main_skips_sticky_cleanly_without_bogus_pr_comment(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """
    Negative control 1: workflow_run:completed for a direct push to main (event == 'push')
    must never query commit pulls or post a bogus comment on a previously merged PR.
    """
    server = FakeGitHubServer(
        run_event="push",
        head_branch="main",
        run_pull_requests=[],
        jobs=_jobs_payload(include_pr_evidence=False),
        # Even if GitHub associates the merge commit with PR #88, push runs must never post to it.
        commit_pulls=[{"number": PR_NUMBER, "state": "closed", "head": {"ref": BRANCH, "sha": HEAD_SHA}}],
    )

    assert _run_against(server, _config(tmp_path, pull_request_number=None)) == 0

    assert server.comments == {}
    assert not any(method in {"POST", "PATCH"} for method, _ in server.requests)
    assert not any(path.endswith("/pulls") for _, path in server.requests)
    report = json.loads((tmp_path / "ci-observability.json").read_text())
    assert report["provenance"]["pull_request_number"] is None
    assert "::warning::" not in capsys.readouterr().out


@pytest.mark.parametrize("observed_run_status", ["completed", "in_progress"], ids=["run-completed", "eventual-consistency-lag"])
def test_negative_control_late_start_never_overwrites_finished_sticky_comment(
    tmp_path: Path,
    observed_run_status: str,
) -> None:
    """
    Negative control 2: a late sticky-phase:start arriving after the finished report was already
    published must never downgrade the comment back to 'CI is running' (whether GitHub already
    reports the run as completed or still lags as in_progress).
    """
    server = FakeGitHubServer(
        run_event="pull_request",
        run_status="completed",
        run_conclusion="success",
        run_pull_requests=[],
        jobs=_jobs_payload(include_pr_evidence=True),
    )

    assert _run_against(server, _config(tmp_path, pull_request_number=None)) == 0
    assert len(server.comments) == 1
    comment_id = next(iter(server.comments))
    finished_body = server.comments[comment_id]["body"]
    assert "<!-- ci-observability-phase finished -->" in finished_body
    assert "Passed in" in finished_body

    # Simulate a late start observer for the exact same run/attempt.
    server.run_status = observed_run_status
    server.run_conclusion = None if observed_run_status == "in_progress" else "success"
    server.commit_pulls = [{"number": PR_NUMBER, "state": "open", "head": {"ref": BRANCH, "sha": HEAD_SHA}}]
    requests_before = len(server.requests)

    assert _run_against(
        server,
        _config(tmp_path, pull_request_number=None, sticky_phase=StickyPhase.START),
        observed_at=OBSERVED_AT + timedelta(seconds=30),
    ) == 0

    assert list(server.comments) == [comment_id]
    assert server.comments[comment_id]["body"] == finished_body
    new_requests = server.requests[requests_before:]
    assert not any(method in {"POST", "PATCH"} for method, _ in new_requests)


def test_pr_run_with_unresolvable_pr_emits_clear_diagnostic_instead_of_silently_dropping(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """PR runs with post-sticky:true must never silently drop sticky publication when resolution fails."""
    server = FakeGitHubServer(
        run_event="pull_request",
        run_pull_requests=[],
        jobs=_jobs_payload(include_pr_evidence=False),
        commit_pulls=[],
    )

    assert _run_against(server, _config(tmp_path, pull_request_number=None)) == 0

    assert server.comments == {}
    output = capsys.readouterr().out
    assert "::warning::CI observability sticky skipped:" in output
    assert str(RUN_ID) in output


def test_pr_run_with_ambiguous_commit_pulls_refuses_to_guess_and_warns(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    server = FakeGitHubServer(
        run_event="pull_request",
        run_pull_requests=[],
        jobs=_jobs_payload(include_pr_evidence=False),
        commit_pulls=[
            {"number": PR_NUMBER, "state": "open", "head": {"ref": BRANCH, "sha": HEAD_SHA}},
            {"number": PR_NUMBER + 1, "state": "open", "head": {"ref": BRANCH, "sha": HEAD_SHA}},
        ],
    )

    assert _run_against(server, _config(tmp_path, pull_request_number=None)) == 0

    assert server.comments == {}
    output = capsys.readouterr().out
    assert "::warning::CI observability sticky skipped: ambiguous pull requests" in output


def test_pr_run_with_403_on_commit_lookup_or_comment_write_emits_permission_hint(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    lookup_403 = FakeGitHubServer(
        run_event="pull_request",
        run_pull_requests=[],
        jobs=_jobs_payload(include_pr_evidence=False),
        commit_pulls_status=403,
    )
    assert _run_against(lookup_403, _config(tmp_path, pull_request_number=None)) == 0
    lookup_out = capsys.readouterr().out
    assert "::warning::CI observability sticky skipped:" in lookup_out
    assert "403" in lookup_out and "pull-requests:" in lookup_out

    write_403 = FakeGitHubServer(
        run_event="pull_request",
        run_pull_requests=[{"number": PR_NUMBER}],
        jobs=_jobs_payload(include_pr_evidence=False),
        comment_write_status=403,
    )
    assert _run_against(write_403, _config(tmp_path, pull_request_number=None)) == 0
    write_out = capsys.readouterr().out
    assert "::warning::CI observability sticky unavailable:" in write_out
    assert "pull-requests: write" in write_out


def test_fork_pr_ignores_untrusted_evidence_step_marker_and_uses_commit_lookup(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A fork PR cannot spoof 'PR evidence #<other>' to redirect PR resolution away from GitHub's API."""
    spoofed_jobs = _jobs_payload(include_pr_evidence=True)
    spoofed_jobs[0]["steps"][1]["name"] = f"PR evidence #999 head {HEAD_SHA}"
    server = FakeGitHubServer(
        run_event="pull_request",
        run_pull_requests=[],
        jobs=spoofed_jobs,
        repository_id=1001,
        head_repository_id=2002,
        commit_pulls=[{"number": PR_NUMBER, "state": "open", "head": {"ref": BRANCH, "sha": HEAD_SHA}}],
        comments={COMMENT_ID: {"id": COMMENT_ID, "user": BOT_AUTHOR, "body": _start_comment_body()}},
    )

    assert _run_against(server, _config(tmp_path, pull_request_number=None)) == 0

    assert ("GET", f"/repos/{REPO}/commits/{HEAD_SHA}/pulls") in server.requests
    assert list(server.comments) == [COMMENT_ID]
    assert "<!-- ci-observability-phase finished -->" in server.comments[COMMENT_ID]["body"]
    report = json.loads((tmp_path / "ci-observability.json").read_text())
    assert report["provenance"]["pull_request_number"] == PR_NUMBER
    assert "::warning::" not in capsys.readouterr().out


def test_plan_phase_resolves_pr_from_evidence_marker_then_completed_replaces_plan(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """sticky-phase:plan resolves PR #88 from step markers when pull-request-number is omitted."""
    server = FakeGitHubServer(
        run_event="pull_request",
        run_status="in_progress",
        run_conclusion=None,
        run_pull_requests=[],
        jobs=_jobs_payload(include_pr_evidence=True, status="in_progress", conclusion=None),
        comments={COMMENT_ID: {"id": COMMENT_ID, "user": BOT_AUTHOR, "body": _start_comment_body()}},
    )

    assert _run_against(
        server,
        _config(tmp_path, pull_request_number=None, sticky_phase=StickyPhase.PLAN),
        observed_at=CREATED_AT + timedelta(seconds=30),
    ) == 0
    assert list(server.comments) == [COMMENT_ID]
    assert "<!-- ci-observability-phase plan -->" in server.comments[COMMENT_ID]["body"]
    assert not any(path.endswith("/pulls") for _, path in server.requests)

    server.run_status = "completed"
    server.run_conclusion = "success"
    server.jobs = _jobs_payload(include_pr_evidence=True, status="completed", conclusion="success")
    assert _run_against(server, _config(tmp_path, pull_request_number=None), observed_at=OBSERVED_AT) == 0
    assert list(server.comments) == [COMMENT_ID]
    assert "<!-- ci-observability-phase finished -->" in server.comments[COMMENT_ID]["body"]
    assert "Passed in" in server.comments[COMMENT_ID]["body"]
    assert "::warning::" not in capsys.readouterr().out


def test_pull_request_target_without_pull_requests_never_queries_base_commit_pulls(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Negative control: pull_request_target head_sha is the base branch commit, never a PR head."""
    server = FakeGitHubServer(
        run_event="pull_request_target",
        head_branch="main",
        run_pull_requests=[],
        jobs=_jobs_payload(include_pr_evidence=True),
        commit_pulls=[{"number": 999, "state": "open", "head": {"ref": "main", "sha": HEAD_SHA}}],
    )

    assert _run_against(server, _config(tmp_path, pull_request_number=None)) == 0

    assert server.comments == {}
    assert not any(path.endswith("/pulls") for _, path in server.requests)
    output = capsys.readouterr().out
    assert "::warning::CI observability sticky skipped: pull_request_target" in output


def test_upsert_sticky_suppression_emits_diagnostic_when_pr_head_moved(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """When a newer commit moved the PR head, upsert_sticky suppresses without silent drop."""
    newer_sha = "f" * 40
    server = FakeGitHubServer(
        run_event="pull_request",
        run_pull_requests=[{"number": PR_NUMBER}],
        jobs=_jobs_payload(include_pr_evidence=True),
        pr_head_sha=newer_sha,
    )

    assert _run_against(server, _config(tmp_path, pull_request_number=None)) == 0

    assert server.comments == {}
    output = capsys.readouterr().out
    assert "::notice::CI observability sticky skipped:" in output
    assert f"pull request #{PR_NUMBER} head moved" in output
