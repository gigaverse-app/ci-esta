"""End-to-end bounded freshness, cost-efficient search, and decision explanations for resolve-lane-evidence."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import zlib
from pathlib import Path

import pytest
import yaml

from ci_esta.ci_observability.lane_decisions import LaneRecord
from ci_esta.measurements import ReuseMeasurement
from tests.testing.git_repo import commit, write

ROOT = Path(__file__).resolve().parents[2]
ACTION = ROOT / "actions/resolve-lane-evidence"
STRICT_FAKE = ROOT / "tests/ci/github_rest_fake.cjs"

NOW_MS = 1_797_861_605_723  # 2026-12-21T14:00:05.723Z
HOUR_MS = 3_600_000
INPUT_PATHS = ["src", "tests", "pyproject.toml", "uv.lock"]
LANES = {
    "tests": "Test suite",
    "compat": "Python compatibility",
    "contracts": "Runtime contracts",
}


def _iso(ms: int) -> str:
    # Format UTC ISO timestamp via Python stdlib without external deps.
    from datetime import datetime, timezone

    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _compute_receipt(workspace: Path | None, target_sha: str, paths: list[str], execution_context: str = "") -> str:
    script = r"""
const {inventoryIdentity, validationReceipt} = require(process.env.ACTION + '/inputs.cjs');
const {strictGithub} = require(process.env.FAKE);
const github = strictGithub({git: {}});
(async () => {
  const id = await inventoryIdentity(github, null, {owner:'o', repo:'r'}, process.env.SHA, JSON.parse(process.env.PATHS));
  process.stdout.write(validationReceipt(id, process.env.CTX));
})().catch((e) => { console.error(e); process.exit(1); });
"""
    result = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        check=True,
        env={
            **os.environ,
            "ACTION": str(ACTION),
            "FAKE": str(STRICT_FAKE),
            "GITHUB_WORKSPACE": str(workspace) if workspace else "",
            "SHA": target_sha,
            "PATHS": json.dumps(paths),
            "CTX": execution_context,
        },
    )
    return result.stdout.strip()


def _run_action(
    *,
    workspace: Path | None,
    event_name: str,
    sha: str,
    ref: str = "refs/heads/main",
    attempt: int = 1,
    lanes: dict[str, str] | None = None,
    input_paths: list[str] | None = None,
    execution_context: str = "",
    allow_reuse: str = "true",
    reuse_after_merge: str = "true",
    reuse_version_only_release: str = "false",
    max_age_hours: str | None = None,
    selection_keys: list[str] | None = None,
    selection: dict[str, bool] | None = None,
    selection_outcome: str = "success",
    selection_report: dict[str, object] | None = None,
    payload: dict[str, object] | None = None,
    pr_runs: list[dict[str, object]] | None = None,
    push_runs: list[dict[str, object]] | None = None,
    older_push_runs: list[dict[str, object]] | None = None,
    jobs_by_run: dict[str, list[dict[str, object]]] | None = None,
    associated_prs: dict[str, list[dict[str, object]]] | None = None,
    pr_details: dict[str, dict[str, object]] | None = None,
    check_runs: dict[str, list[dict[str, object]]] | None = None,
    total_count_override: int | None = None,
    fail_pr_runs_status: int | None = None,
    fail_pr_runs_message: str | None = None,
    fail_pr_runs_headers: dict[str, str] | None = None,
    fail_push_runs_status: int | None = None,
    fail_checks_status: int | None = None,
    fail_checks_message: str | None = None,
    fail_jobs_run_id: int | None = None,
    now_ms: int = NOW_MS,
) -> dict[str, object]:
    script = yaml.safe_load((ACTION / "action.yml").read_text(encoding="utf-8"))["runs"]["steps"][0]["with"]["script"]
    harness = r"""
const input = JSON.parse(process.env.CASE);
const {strictGithub} = require(process.env.GITHUB_REST_FAKE);
const DateOrig = Date;
// Pin Date.now() so freshness boundary assertions are exact to the millisecond.
Date.now = () => input.nowMs;
const reads = [];
const allRuns = [...(input.prRuns || []), ...(input.pushRuns || []), ...(input.olderPushRuns || [])];
const github = strictGithub({
  git: {
    getCommit: async ({commit_sha}) => {
      reads.push(`git:commit:${commit_sha}`);
      throw new Error(`remote git object unavailable: ${commit_sha}`);
    },
  },
  actions: {
    getWorkflowRun: async ({run_id}) => {
      reads.push(`run:${run_id}`);
      if (run_id === 9999) return {data: {id: 9999, workflow_id: 55}};
      const found = allRuns.find((r) => r.id === run_id);
      if (!found) throw new Error(`missing run ${run_id}`);
      return {data: {workflow_id: 55, ...found}};
    },
    listWorkflowRuns: async (args) => {
      const tag = args.event === 'push'
        ? (args.head_sha ? `push-sha-runs:${args.head_sha}` : args.created?.startsWith('<') ? 'older-push-runs' : 'push-runs')
        : 'pr-runs';
      reads.push(tag);
      if (tag === 'pr-runs' && input.failPrRunsStatus) {
        const err = Object.assign(
          new Error(input.failPrRunsMessage || `HTTP ${input.failPrRunsStatus}`),
          {status: input.failPrRunsStatus},
        );
        if (input.failPrRunsHeaders) err.response = {headers: input.failPrRunsHeaders};
        throw err;
      }
      if (tag === 'push-runs' && input.failPushRunsStatus) {
        throw Object.assign(new Error(`HTTP ${input.failPushRunsStatus}`), {status: input.failPushRunsStatus});
      }
      if (args.event === 'push' && args.head_sha) {
        const matched = (input.pushRuns || []).filter((r) => r.head_sha === args.head_sha);
        return {data: {total_count: matched.length, workflow_runs: matched.map((r) => ({workflow_id: 55, ...r}))}};
      }
      if (args.event === 'push') {
        const list = args.created?.startsWith('<') ? (input.olderPushRuns || []) : (input.pushRuns || []);
        return {data: {total_count: list.length, workflow_runs: list.map((r) => ({workflow_id: 55, ...r}))}};
      }
      const list = input.prRuns || [];
      return {
        data: {
          total_count: input.totalCountOverride ?? list.length,
          workflow_runs: list.map((r) => ({workflow_id: 55, ...r})),
        },
      };
    },
    listJobsForWorkflowRun: async ({run_id}) => {
      reads.push(`jobs:${run_id}`);
      if (input.failJobsRunId === run_id) {
        throw new Error('HTTP 502: jobs API unavailable');
      }
      return {data: {jobs: (input.jobsByRun[String(run_id)] || []).map((j, i) => ({id: run_id * 100 + i, ...j}))}};
    },
  },
  checks: {
    listForRef: async ({ref}) => {
      reads.push(`checks:${ref}`);
      if (input.failChecksStatus) {
        throw Object.assign(
          new Error(input.failChecksMessage || `HTTP ${input.failChecksStatus}`),
          {status: input.failChecksStatus},
        );
      }
      return {data: {check_runs: (input.checkRuns[ref] || []).map((c, i) => ({id: i + 1, ...c}))}};
    },
  },
  repos: {
    listPullRequestsAssociatedWithCommit: async ({commit_sha}) => {
      reads.push(`commit-prs:${commit_sha}`);
      return {data: input.associatedPrs[commit_sha] || []};
    },
  },
  pulls: {
    get: async ({pull_number}) => {
      reads.push(`pr:${pull_number}`);
      return {data: input.prDetails[String(pull_number)]};
    },
  },
});
const outputs = {}, infos = [], warnings = [];
const core = {
  setOutput: (k, v) => { outputs[k] = v; },
  info: (m) => infos.push(m),
  warning: (m) => warnings.push(m),
};
const context = {
  eventName: input.eventName,
  ref: input.ref,
  sha: input.sha,
  runId: 9999,
  repo: {owner: 'o', repo: 'r'},
  payload: input.payload,
};
const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
new AsyncFunction('github', 'context', 'core', 'require', 'process', 'getOctokit', input.script)(
  github, context, core, require, process, () => { throw new Error('unexpected dependency client'); },
).then(() => {
  Date.now = DateOrig.now;
  process.stdout.write(JSON.stringify({outputs, infos, warnings, reads}));
}).catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    with tempfile.TemporaryDirectory() as tmp:
        report_path = ""
        if selection_report is not None:
            report_file = Path(tmp) / "selection-report.json"
            report_file.write_text(json.dumps(selection_report), encoding="utf-8")
            report_path = str(report_file)
        env = {
            **os.environ,
            "CASE": json.dumps(
                {
                    "script": script,
                    "nowMs": now_ms,
                    "eventName": event_name,
                    "ref": ref,
                    "sha": sha,
                    "payload": payload or {"repository": {"default_branch": "main"}},
                    "prRuns": pr_runs or [],
                    "pushRuns": push_runs or [],
                    "olderPushRuns": older_push_runs or [],
                    "jobsByRun": jobs_by_run or {},
                    "associatedPrs": associated_prs or {},
                    "prDetails": pr_details or {},
                    "checkRuns": check_runs or {},
                    "totalCountOverride": total_count_override,
                    "failPrRunsStatus": fail_pr_runs_status,
                    "failPrRunsMessage": fail_pr_runs_message,
                    "failPrRunsHeaders": fail_pr_runs_headers,
                    "failPushRunsStatus": fail_push_runs_status,
                    "failChecksStatus": fail_checks_status,
                    "failChecksMessage": fail_checks_message,
                    "failJobsRunId": fail_jobs_run_id,
                }
            ),
            "GITHUB_ACTION_PATH": str(ACTION),
            "GITHUB_REST_FAKE": str(STRICT_FAKE),
            "GITHUB_WORKSPACE": str(workspace) if workspace else "",
            "GITHUB_RUN_ATTEMPT": str(attempt),
            "GITHUB_JOB": "plan",
            "GITHUB_WORKFLOW": "Unit tests",
            "PLANNER_JOB": "Evidence plan",
            "RUNNER_TEMP": tmp,
            "TESTED_MERGE_SHA": sha,
            "ALLOW_REUSE": allow_reuse,
            "EVIDENCE_LANES": json.dumps(lanes if lanes is not None else LANES),
            "EVIDENCE_INPUT_PATHS": json.dumps(input_paths if input_paths is not None else INPUT_PATHS),
            "EVIDENCE_EXECUTION_CONTEXT": execution_context,
            "REUSE_AFTER_MERGE": reuse_after_merge,
            "REUSE_VERSION_ONLY_RELEASE": reuse_version_only_release,
            "SELECTION_KEYS": json.dumps(selection_keys or []),
            "SELECTION": json.dumps(selection or {}),
            "SELECTION_OUTCOME": selection_outcome,
            "SELECTION_REPORT": report_path,
            "DEPENDENCY_TOKEN": "",
        }
        if max_age_hours is not None:
            env["EVIDENCE_MAX_AGE_HOURS"] = max_age_hours
        else:
            env.pop("EVIDENCE_MAX_AGE_HOURS", None)
        completed = subprocess.run(["node", "-e", harness], capture_output=True, text=True, env=env)
        assert completed.returncode == 0, completed.stderr
        result = json.loads(completed.stdout)
        outputs = result["outputs"]
        result["record"] = json.loads(Path(outputs["lanes-path"]).read_bytes())
        if "measurement-path" in outputs:
            result["measurement"] = json.loads(Path(outputs["measurement-path"]).read_bytes())
        return result


def _init_repo(tmp_path: Path) -> tuple[Path, str, str]:
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    write(repo, "src/app.py", "VALUE = 1\n")
    write(repo, "tests/test_app.py", "def test_ok(): assert True\n")
    write(repo, "pyproject.toml", '[project]\nname = "example"\nversion = "1.0.0"\n')
    write(repo, "uv.lock", "version = 1\n")
    base_sha = commit(repo)
    write(repo, "src/app.py", "VALUE = 2\n")
    head_sha = commit(repo)
    return repo, base_sha, head_sha


def _lane_jobs(receipt: str, *, pr_number: int | None = None, head_sha: str | None = None, conclusion: str = "success") -> list[dict[str, object]]:
    jobs: list[dict[str, object]] = []
    if pr_number is not None and head_sha is not None:
        jobs.append(
            {
                "name": "Evidence plan",
                "conclusion": "success",
                "steps": [{"name": f"PR evidence #{pr_number} head {head_sha}", "conclusion": "success"}],
            }
        )
    for job_id, job_name in enumerate(LANES.values(), 1):
        jobs.append(
            {
                "id": job_id,
                "name": job_name,
                "conclusion": conclusion,
                "started_at": _iso(NOW_MS - 25 * HOUR_MS - 20_000),
                "completed_at": _iso(NOW_MS - 25 * HOUR_MS),
                "steps": [{"name": receipt, "conclusion": "success" if conclusion == "success" else "skipped"}],
            }
        )
    return jobs


def test_old_but_identical_post_merge_proof_reuses_under_168h_and_explains_24h_expiry(tmp_path: Path) -> None:
    """Replay of PR #362 (run 50627670606) -> main push (run 50816816476) at age 25h."""
    repo, base_sha, merge_sha = _init_repo(tmp_path)
    ctx = 'scoped ["tests/test_app.py"]'
    receipt = _compute_receipt(repo, merge_sha, INPUT_PATHS, ctx)
    pr_obj = {
        "number": 362,
        "merged": True,
        "merge_commit_sha": merge_sha,
        "created_at": _iso(NOW_MS - 26 * HOUR_MS),
        "base": {"sha": base_sha, "ref": "main", "repo": {"full_name": "o/r"}},
        "head": {"sha": merge_sha, "ref": "feat/uv-image-layers", "repo": {"full_name": "o/r"}},
    }
    pr_run = {
        "id": 50627670606,
        "head_sha": merge_sha,
        "head_branch": "feat/uv-image-layers",
        "event": "pull_request",
        "status": "completed",
        "conclusion": "success",
        "run_attempt": 1,
        "pull_requests": [],  # GitHub omits pull_requests after merge; marker proves ownership.
        "created_at": _iso(NOW_MS - 25 * HOUR_MS - 60_000),
        "updated_at": _iso(NOW_MS - 25 * HOUR_MS),
    }
    # Earlier main push run has different declared inputs (base_sha).
    main_push_run = {
        "id": 50612572085,
        "head_sha": base_sha,
        "head_branch": "main",
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "run_attempt": 1,
        "created_at": _iso(NOW_MS - 20 * HOUR_MS),
        "updated_at": _iso(NOW_MS - 20 * HOUR_MS),
    }
    common = dict(
        workspace=repo,
        event_name="push",
        ref="refs/heads/main",
        sha=merge_sha,
        execution_context=ctx,
        pr_runs=[pr_run],
        push_runs=[main_push_run],
        jobs_by_run={"50627670606": _lane_jobs(receipt, pr_number=362, head_sha=merge_sha)},
        associated_prs={merge_sha: [{"number": 362}]},
        pr_details={"362": pr_obj},
        check_runs={
            merge_sha: [
                {"name": name, "details_url": "https://github.com/o/r/actions/runs/50627670606/job/1"}
                for name in LANES.values()
            ]
        },
    )

    # Default 24h cutoff: rejects safely, reports truthful expiry without false claims or duplicate fetches.
    default_out = _run_action(**common, max_age_hours=None)
    assert json.loads(default_out["outputs"]["reused"]) == {}
    decisions_24 = json.loads(default_out["outputs"]["decisions"])
    for key in LANES:
        assert decisions_24[key]["decision"] == "execute"
        assert decisions_24[key]["reason_code"] == "expired_candidates"
        assert decisions_24[key]["max_age_hours"] == 24
        pr_diag = decisions_24[key]["sources"]["pull_request"]
        assert pr_diag["expired_run_id"] == 50627670606
        assert pr_diag["expired_age_hours"] == 25.0
        assert pr_diag["ownership_verified"] is False
        assert "ownership and jobs not checked" in pr_diag["detail"]
        assert decisions_24[key]["sources"]["default_branch"]["reason_code"] == "inputs_mismatch_local"
    # Already-listed expired PR run must not be re-fetched via getWorkflowRun or have its jobs read.
    assert "run:50627670606" not in default_out["reads"]
    assert "jobs:50627670606" not in default_out["reads"]
    # Non-matching default-branch push run was filtered locally with 0 jobs API calls.
    assert "jobs:50612572085" not in default_out["reads"]

    # Bounded 168h opt-in: reuses all 3 lanes from the 25h-old identical PR proof in 1 shared jobs read.
    opt_in_out = _run_action(**common, max_age_hours="168")
    assert json.loads(opt_in_out["outputs"]["reused"]) == {"tests": True, "compat": True, "contracts": True}
    record = LaneRecord.model_validate(opt_in_out["record"])
    legacy = ReuseMeasurement.model_validate(opt_in_out["measurement"])
    assert [lane.key for lane in record.lanes] == [lane.lane for lane in legacy.lanes] == list(LANES)
    assert all(lane.source and lane.source.run_id == 50627670606 for lane in record.lanes)
    assert all(lane.source.duration_seconds == 20 for lane in record.lanes)
    for job in common["jobs_by_run"]["50627670606"]:
        job.pop("completed_at", None)
    no_clock = _run_action(**common, max_age_hours="168")
    assert no_clock["outputs"]["reused"] == opt_in_out["outputs"]["reused"]
    assert all(lane["source"]["completed_at"] is None and lane["source"]["duration_seconds"] is None
               for lane in no_clock["record"]["lanes"])
    decisions_168 = json.loads(opt_in_out["outputs"]["decisions"])
    for key in LANES:
        assert decisions_168[key]["decision"] == "reused"
        assert decisions_168[key]["reason_code"] == "reused_pr_proof"
        assert decisions_168[key]["provenance"]["source"] == "pull_request"
        assert decisions_168[key]["provenance"]["pull_request"] == 362
        assert decisions_168[key]["provenance"]["run_id"] == 50627670606
        assert decisions_168[key]["provenance"]["age_hours"] == 25.0
    assert opt_in_out["reads"].count("jobs:50627670606") == 1
    assert "push-runs" not in opt_in_out["reads"]
    assert not any(r.startswith("checks:") for r in opt_in_out["reads"])


@pytest.mark.parametrize(
    ("limit_hours", "extra_seconds", "expected_reused"),
    [
        ("24", 0, True),
        ("24", 1, False),
        ("168", 0, True),
        ("168", 1, False),
    ],
    ids=["24h-exact", "24h-plus-1s", "168h-exact", "168h-plus-1s"],
)
def test_expiry_boundary_is_inclusive_at_limit_and_rejects_one_second_past(
    tmp_path: Path, limit_hours: str, extra_seconds: int, expected_reused: bool
) -> None:
    """INVARIANT: proof at age == max-age-hours is reusable; 1 second older is rejected."""
    repo, base_sha, head_sha = _init_repo(tmp_path)
    receipt = _compute_receipt(repo, head_sha, INPUT_PATHS)
    age_ms = int(limit_hours) * HOUR_MS + extra_seconds * 1000
    pr_payload = {
        "repository": {"default_branch": "main"},
        "pull_request": {
            "number": 12,
            "created_at": _iso(NOW_MS - 200 * HOUR_MS),
            "base": {"sha": base_sha, "ref": "main", "repo": {"full_name": "o/r"}},
            "head": {"sha": head_sha, "ref": "feat/boundary", "repo": {"full_name": "o/r"}},
        },
    }
    pr_run = {
        "id": 77,
        "head_sha": head_sha,
        "head_branch": "feat/boundary",
        "event": "pull_request",
        "status": "completed",
        "conclusion": "success",
        "run_attempt": 1,
        "pull_requests": [{"number": 12}],
        "created_at": _iso(NOW_MS - age_ms - 5_000),
        "updated_at": _iso(NOW_MS - age_ms),
    }
    out = _run_action(
        workspace=repo,
        event_name="pull_request",
        ref="refs/pull/12/merge",
        sha=head_sha,
        lanes={"tests": "Test suite"},
        max_age_hours=limit_hours,
        payload=pr_payload,
        pr_runs=[pr_run],
        jobs_by_run={"77": [dict(job, completed_at=pr_run["updated_at"]) for job in _lane_jobs(receipt)]},
    )
    reused = json.loads(out["outputs"]["reused"])
    decisions = json.loads(out["outputs"]["decisions"])
    assert bool(reused.get("tests")) is expected_reused
    if expected_reused:
        assert decisions["tests"]["reason_code"] == "reused_pr_proof"
    else:
        assert decisions["tests"]["reason_code"] == "expired_candidates"
        assert decisions["tests"]["sources"]["pull_request"]["ownership_verified"] is True


@pytest.mark.parametrize("raw_limit", ["0", "-1", "169", "720", "abc", "", "Infinity", "24h"])
def test_invalid_or_over_ceiling_max_age_hours_never_widens_reuse(tmp_path: Path, raw_limit: str) -> None:
    """INVARIANT: invalid or >168h freshness config refuses reuse, warns, and makes 0 discovery calls."""
    repo, base_sha, head_sha = _init_repo(tmp_path)
    receipt = _compute_receipt(repo, head_sha, INPUT_PATHS)
    pr_payload = {
        "repository": {"default_branch": "main"},
        "pull_request": {
            "number": 19,
            "created_at": _iso(NOW_MS - HOUR_MS),
            "base": {"sha": base_sha, "ref": "main", "repo": {"full_name": "o/r"}},
            "head": {"sha": head_sha, "ref": "feat/invalid", "repo": {"full_name": "o/r"}},
        },
    }
    fresh_run = {
        "id": 88,
        "head_sha": head_sha,
        "head_branch": "feat/invalid",
        "event": "pull_request",
        "status": "completed",
        "conclusion": "success",
        "run_attempt": 1,
        "pull_requests": [{"number": 19}],
        "updated_at": _iso(NOW_MS - 60_000),
    }
    out = _run_action(
        workspace=repo,
        event_name="pull_request",
        ref="refs/pull/19/merge",
        sha=head_sha,
        lanes={"tests": "Test suite"},
        max_age_hours=raw_limit,
        payload=pr_payload,
        pr_runs=[fresh_run],
        jobs_by_run={"88": _lane_jobs(receipt)},
    )
    assert json.loads(out["outputs"]["reused"]) == {}
    assert out["outputs"]["receipt"] == receipt
    decisions = json.loads(out["outputs"]["decisions"])
    assert decisions["tests"]["reason_code"] == "invalid_max_age_hours"
    assert any("invalid max-age-hours" in w for w in out["warnings"])
    assert out["reads"] == []


def test_changed_inputs_scope_mismatch_and_per_lane_reasons(tmp_path: Path) -> None:
    """Each non-reused lane reports its own factual reason without extra API calls."""
    repo, base_sha, head_sha = _init_repo(tmp_path)
    old_receipt = _compute_receipt(repo, base_sha, INPUT_PATHS, "scoped-a")
    new_receipt = _compute_receipt(repo, head_sha, INPUT_PATHS, "scoped-a")
    assert old_receipt != new_receipt
    pr_payload = {
        "repository": {"default_branch": "main"},
        "pull_request": {
            "number": 21,
            "created_at": _iso(NOW_MS - 10 * HOUR_MS),
            "base": {"sha": base_sha, "ref": "main", "repo": {"full_name": "o/r"}},
            "head": {"sha": head_sha, "ref": "feat/mixed", "repo": {"full_name": "o/r"}},
        },
    }
    pr_run = {
        "id": 91,
        "head_sha": head_sha,
        "head_branch": "feat/mixed",
        "event": "pull_request",
        "status": "completed",
        "conclusion": "success",
        "run_attempt": 1,
        "pull_requests": [{"number": 21}],
        "updated_at": _iso(NOW_MS - HOUR_MS),
    }
    mixed_jobs = [
        {"name": "Test suite", "conclusion": "success", "steps": [{"name": new_receipt, "conclusion": "success"}]},
        {"name": "Python compatibility", "conclusion": "success", "steps": [{"name": old_receipt, "conclusion": "success"}]},
        {"name": "Runtime contracts", "conclusion": "skipped", "steps": []},
        {"name": "No receipt lane", "conclusion": "success", "steps": [{"name": "Run checks", "conclusion": "success"}]},
    ]
    lanes = {**LANES, "noreceipt": "No receipt lane", "missing": "Never ran lane"}
    out = _run_action(
        workspace=repo,
        event_name="pull_request",
        ref="refs/pull/21/merge",
        sha=head_sha,
        lanes=lanes,
        execution_context="scoped-a",
        max_age_hours="168",
        payload=pr_payload,
        pr_runs=[pr_run],
        jobs_by_run={"91": mixed_jobs},
    )
    assert json.loads(out["outputs"]["reused"]) == {"tests": True}
    decisions = json.loads(out["outputs"]["decisions"])
    assert decisions["tests"]["reason_code"] == "reused_pr_proof"
    assert decisions["compat"]["reason_code"] == "receipt_mismatch"
    assert decisions["contracts"]["reason_code"] == "job_not_successful"
    assert decisions["noreceipt"]["reason_code"] == "missing_receipt"
    assert decisions["missing"]["reason_code"] == "job_not_in_run"

    # Execution-context change on identical Git tree produces receipt_mismatch.
    scope_out = _run_action(
        workspace=repo,
        event_name="pull_request",
        ref="refs/pull/21/merge",
        sha=head_sha,
        lanes={"tests": "Test suite"},
        execution_context="scoped-b",
        max_age_hours="168",
        payload=pr_payload,
        pr_runs=[pr_run],
        jobs_by_run={"91": mixed_jobs},
    )
    assert json.loads(scope_out["outputs"]["reused"]) == {}
    assert json.loads(scope_out["outputs"]["decisions"])["tests"]["reason_code"] == "receipt_mismatch"

    # Fallback selection report rejects before any GitHub API calls and names selection_fallback.
    fallback_out = _run_action(
        workspace=repo,
        event_name="pull_request",
        ref="refs/pull/21/merge",
        sha=head_sha,
        lanes={"tests": "Test suite"},
        selection_keys=["unit"],
        selection={"unit": True},
        selection_outcome="success",
        selection_report={"lanes": {"unit": True}, "reason": "fallback: missing git history"},
        max_age_hours="168",
        payload=pr_payload,
    )
    assert json.loads(fallback_out["outputs"]["reused"]) == {}
    assert json.loads(fallback_out["outputs"]["decisions"])["tests"]["reason_code"] == "selection_fallback"
    assert fallback_out["reads"] == []


@pytest.mark.parametrize(
    ("variant", "expected_code"),
    [
        ("pr-failure", "contradicted_pr_evidence"),
        ("pr-rerun-failure", "contradicted_pr_evidence"),
        ("default-failure", "contradicted_default_branch"),
        ("older-default-rerun-failure", "revoked_by_older_rerun"),
        ("rerun-pass-only", "rerun_attempt_cannot_prove"),
    ],
)
def test_revoked_proof_cannot_be_resurrected_at_168h(tmp_path: Path, variant: str, expected_code: str) -> None:
    """INVARIANT: raising max-age-hours to 168h never weakens failure revocation or first-attempt rules."""
    repo, base_sha, head_sha = _init_repo(tmp_path)
    receipt = _compute_receipt(repo, head_sha, INPUT_PATHS)
    pr_payload = {
        "repository": {"default_branch": "main"},
        "pull_request": {
            "number": 33,
            "created_at": _iso(NOW_MS - 120 * HOUR_MS),
            "base": {"sha": base_sha, "ref": "main", "repo": {"full_name": "o/r"}},
            "head": {"sha": head_sha, "ref": "feat/revoke", "repo": {"full_name": "o/r"}},
        },
    }
    pr_runs: list[dict[str, object]] = []
    push_runs: list[dict[str, object]] = []
    older_push_runs: list[dict[str, object]] = []
    jobs_by_run: dict[str, list[dict[str, object]]] = {}

    if variant in {"pr-failure", "pr-rerun-failure"}:
        pr_runs = [
            {
                "id": 10, "head_sha": head_sha, "head_branch": "feat/revoke", "event": "pull_request",
                "status": "completed", "conclusion": "success", "run_attempt": 1,
                "pull_requests": [{"number": 33}], "updated_at": _iso(NOW_MS - 50 * HOUR_MS),
            },
            {
                "id": 11, "head_sha": head_sha, "head_branch": "feat/revoke", "event": "pull_request",
                "status": "completed", "conclusion": "failure",
                "run_attempt": 2 if variant == "pr-rerun-failure" else 1,
                "pull_requests": [{"number": 33}], "updated_at": _iso(NOW_MS - 2 * HOUR_MS),
            },
        ]
        # Older default-branch pass must also stay blocked by the newer PR failure.
        push_runs = [
            {
                "id": 20, "head_sha": head_sha, "head_branch": "main", "event": "push",
                "status": "completed", "conclusion": "success", "run_attempt": 1,
                "created_at": _iso(NOW_MS - 40 * HOUR_MS), "updated_at": _iso(NOW_MS - 40 * HOUR_MS),
            }
        ]
        jobs_by_run = {
            "10": _lane_jobs(receipt),
            "11": _lane_jobs(receipt, conclusion="failure"),
            "20": _lane_jobs(receipt),
        }
    elif variant == "default-failure":
        push_runs = [
            {
                "id": 20, "head_sha": head_sha, "head_branch": "main", "event": "push",
                "status": "completed", "conclusion": "success", "run_attempt": 1,
                "created_at": _iso(NOW_MS - 72 * HOUR_MS), "updated_at": _iso(NOW_MS - 72 * HOUR_MS),
            },
            {
                "id": 21, "head_sha": head_sha, "head_branch": "main", "event": "push",
                "status": "completed", "conclusion": "failure", "run_attempt": 2,
                "created_at": _iso(NOW_MS - 2 * HOUR_MS), "updated_at": _iso(NOW_MS - 2 * HOUR_MS),
            },
        ]
        jobs_by_run = {"20": _lane_jobs(receipt), "21": _lane_jobs(receipt, conclusion="failure")}
    elif variant == "older-default-rerun-failure":
        push_runs = [
            {
                "id": 20, "head_sha": head_sha, "head_branch": "main", "event": "push",
                "status": "completed", "conclusion": "success", "run_attempt": 1,
                "created_at": _iso(NOW_MS - 72 * HOUR_MS), "updated_at": _iso(NOW_MS - 72 * HOUR_MS),
            }
        ]
        older_push_runs = [
            {
                "id": 22, "head_sha": head_sha, "head_branch": "main", "event": "push",
                "status": "completed", "conclusion": "failure", "run_attempt": 2,
                "created_at": _iso(NOW_MS - 240 * HOUR_MS), "updated_at": _iso(NOW_MS - 1 * HOUR_MS),
            }
        ]
        jobs_by_run = {"20": _lane_jobs(receipt), "22": _lane_jobs(receipt, conclusion="failure")}
    elif variant == "rerun-pass-only":
        pr_runs = [
            {
                "id": 12, "head_sha": head_sha, "head_branch": "feat/revoke", "event": "pull_request",
                "status": "completed", "conclusion": "success", "run_attempt": 2,
                "pull_requests": [{"number": 33}], "updated_at": _iso(NOW_MS - 30 * HOUR_MS),
            }
        ]
        jobs_by_run = {"12": _lane_jobs(receipt)}

    out = _run_action(
        workspace=repo,
        event_name="pull_request",
        ref="refs/pull/33/merge",
        sha=head_sha,
        lanes={"tests": "Test suite"},
        max_age_hours="168",
        payload=pr_payload,
        pr_runs=pr_runs,
        push_runs=push_runs,
        older_push_runs=older_push_runs,
        jobs_by_run=jobs_by_run,
    )
    assert json.loads(out["outputs"]["reused"]) == {}
    assert json.loads(out["outputs"]["decisions"])["tests"]["reason_code"] == expected_code


def test_default_branch_search_prefilters_locally_and_caps_shallow_job_reads(tmp_path: Path) -> None:
    """INVARIANT: 168h reuse never fetches a week of unrelated default-branch jobs."""
    repo, base_sha, _ = _init_repo(tmp_path)
    # Create 60 distinct commits on main over 168h; commit #50 matches a docs-only PR later.
    main_commits: list[str] = [base_sha]
    for idx in range(1, 61):
        write(repo, "src/app.py", f"VALUE = {idx}\n")
        main_commits.append(commit(repo))
    target_old_sha = main_commits[10]
    # Add a release-only-like child commit whose first parent matches target_old_sha,
    # and a brand-new PR head commit that matches NO main commit.
    write(repo, "src/app.py", "VALUE = 99999\n")
    new_pr_sha = commit(repo)

    push_runs = [
        {
            "id": 1000 + idx,
            "head_sha": sha,
            "head_branch": "main",
            "event": "push",
            "status": "completed",
            "conclusion": "success",
            "run_attempt": 1,
            "created_at": _iso(NOW_MS - (61 - idx) * 2 * HOUR_MS),
            "updated_at": _iso(NOW_MS - (61 - idx) * 2 * HOUR_MS),
        }
        for idx, sha in enumerate(main_commits[1:], start=1)
    ]

    # Case 1: New code change on PR with full local checkout -> 0 default-branch jobs API calls!
    pr_payload_new = {
        "repository": {"default_branch": "main"},
        "pull_request": {
            "number": 50,
            "created_at": _iso(NOW_MS - HOUR_MS),
            "base": {"sha": main_commits[-1], "ref": "main", "repo": {"full_name": "o/r"}},
            "head": {"sha": new_pr_sha, "ref": "feat/new-code", "repo": {"full_name": "o/r"}},
        },
    }
    miss_out = _run_action(
        workspace=repo,
        event_name="pull_request",
        ref="refs/pull/50/merge",
        sha=new_pr_sha,
        lanes=LANES,
        max_age_hours="168",
        payload=pr_payload_new,
        push_runs=push_runs,
    )
    assert json.loads(miss_out["outputs"]["reused"]) == {}
    assert [r for r in miss_out["reads"] if r.startswith("jobs:")] == []
    decisions_miss = json.loads(miss_out["outputs"]["decisions"])
    assert decisions_miss["tests"]["sources"]["default_branch"]["reason_code"] == "inputs_mismatch_local"
    assert decisions_miss["tests"]["sources"]["default_branch"]["filtered_runs"] == 60

    # Case 2: Target matches commit from ~102h ago -> skips 59 unrelated commits locally, reads only matching run!
    old_receipt = _compute_receipt(repo, target_old_sha, INPUT_PATHS)
    pr_payload_old = {
        "repository": {"default_branch": "main"},
        "pull_request": {
            "number": 51,
            "created_at": _iso(NOW_MS - HOUR_MS),
            "base": {"sha": main_commits[-1], "ref": "main", "repo": {"full_name": "o/r"}},
            "head": {"sha": target_old_sha, "ref": "feat/revert", "repo": {"full_name": "o/r"}},
        },
    }
    hit_out = _run_action(
        workspace=repo,
        event_name="pull_request",
        ref="refs/pull/51/merge",
        sha=target_old_sha,
        lanes=LANES,
        max_age_hours="168",
        payload=pr_payload_old,
        push_runs=push_runs,
        # Run 1010 is target_old_sha; run 1011 has target_old_sha as its ^1 parent (checked for release-only safety).
        jobs_by_run={
            "1010": [dict(job, completed_at=push_runs[9]["updated_at"]) for job in _lane_jobs(old_receipt)],
            "1011": [],
        },
    )
    assert json.loads(hit_out["outputs"]["reused"]) == {"tests": True, "compat": True, "contracts": True}
    job_reads = sorted({r for r in hit_out["reads"] if r.startswith("jobs:")})
    assert job_reads == ["jobs:1010", "jobs:1011"]
    hit_decisions = json.loads(hit_out["outputs"]["decisions"])
    assert hit_decisions["tests"]["reason_code"] == "reused_default_branch_proof"
    assert hit_decisions["tests"]["provenance"]["run_id"] == 1010
    assert hit_decisions["tests"]["provenance"]["age_hours"] == 102.0

    # Case 3: Shallow checkout (commits absent locally) with 80 main push runs -> capped at 40 jobs reads!
    synthetic_runs = [
        {
            "id": 2000 + idx,
            "head_sha": f"{idx:040x}",
            "head_branch": "main",
            "event": "push",
            "status": "completed",
            "conclusion": "success",
            "run_attempt": 1,
            "created_at": _iso(NOW_MS - idx * HOUR_MS),
            "updated_at": _iso(NOW_MS - idx * HOUR_MS),
        }
        for idx in range(1, 81)
    ]
    shallow_out = _run_action(
        workspace=repo,
        event_name="pull_request",
        ref="refs/pull/50/merge",
        sha=new_pr_sha,
        lanes={"tests": "Test suite"},
        max_age_hours="168",
        payload=pr_payload_new,
        push_runs=synthetic_runs,
    )
    assert json.loads(shallow_out["outputs"]["reused"]) == {}
    shallow_job_reads = [r for r in shallow_out["reads"] if r.startswith("jobs:")]
    assert len(shallow_job_reads) == 40
    shallow_diag = json.loads(shallow_out["outputs"]["decisions"])["tests"]["sources"]["default_branch"]
    assert shallow_diag["reason_code"] == "job_inspection_limit"
    assert shallow_diag["inspected_runs"] == 40
    assert shallow_diag["total_candidates"] == 80


@pytest.mark.parametrize(
    ("kwargs", "expected_code"),
    [
        ({"total_count_override": 1001}, "api_limit_exceeded"),
        (
            {
                "fail_pr_runs_status": 403,
                "fail_pr_runs_message": "Resource not accessible by integration",
            },
            "permission_denied",
        ),
        (
            {
                "fail_pr_runs_status": 403,
                "fail_pr_runs_message": "API rate limit exceeded",
                "fail_pr_runs_headers": {"x-ratelimit-remaining": "0"},
            },
            "rate_limited",
        ),
        (
            {
                "fail_checks_status": 403,
                "fail_checks_message": "Resource not accessible by integration",
            },
            "permission_denied",
        ),
        ({"fail_push_runs_status": 429}, "rate_limited"),
    ],
    ids=[
        "github-1000-limit",
        "pr-403-permission-denied",
        "pr-403-rate-limit",
        "checks-403-permission-denied",
        "push-429-rate-limit",
    ],
)
def test_api_limits_and_throttling_fail_conservatively_with_specific_reasons(
    tmp_path: Path, kwargs: dict[str, object], expected_code: str
) -> None:
    """INVARIANT: completeness limits, 403 permission denials, and 403/429 throttling stop optional reads and execute fresh."""
    repo, base_sha, head_sha = _init_repo(tmp_path)
    receipt = _compute_receipt(repo, head_sha, INPUT_PATHS)
    pr_payload = {
        "repository": {"default_branch": "main"},
        "pull_request": {
            "number": 60,
            "created_at": _iso(NOW_MS - 5 * HOUR_MS),
            "base": {"sha": base_sha, "ref": "main", "repo": {"full_name": "o/r"}},
            "head": {"sha": head_sha, "ref": "feat/limits", "repo": {"full_name": "o/r"}},
        },
    }
    out = _run_action(
        workspace=repo,
        event_name="pull_request",
        ref="refs/pull/60/merge",
        sha=head_sha,
        lanes={"tests": "Test suite"},
        max_age_hours="168",
        payload=pr_payload,
        pr_runs=[],
        push_runs=[
            {
                "id": 300,
                "head_sha": head_sha,
                "head_branch": "main",
                "event": "push",
                "status": "completed",
                "conclusion": "success",
                "run_attempt": 1,
                "created_at": _iso(NOW_MS - HOUR_MS),
                "updated_at": _iso(NOW_MS - HOUR_MS),
            }
        ],
        jobs_by_run={"300": _lane_jobs(receipt)},
        **kwargs,
    )
    assert json.loads(out["outputs"]["reused"]) == {}
    decision = json.loads(out["outputs"]["decisions"])["tests"]
    assert decision["reason_code"] == expected_code
    if kwargs.get("fail_checks_status") == 403:
        assert "checks: read" in decision["reason"]
        assert any("checks: read" in warning for warning in out["warnings"])
        assert "push-runs" not in out["reads"]


@pytest.mark.parametrize(
    ("scenario", "expected_code"),
    [
        ("fork_pr", "fork_pull_request"),
        ("rerun_pr", "rerun_attempt"),
        ("rerun_push", "rerun_attempt"),
        ("workflow_dispatch", "ineligible_event"),
        ("schedule", "ineligible_event"),
        ("workflow_call", "ineligible_event"),
        ("tag_push", "non_branch_push"),
        ("push_without_after_merge", "after_merge_disabled"),
        ("push_without_input_paths", "missing_input_paths"),
        ("allow_reuse_false", "reuse_disabled"),
    ],
)
def test_unsafe_events_never_consume_pr_or_default_branch_proof(
    tmp_path: Path, scenario: str, expected_code: str
) -> None:
    """INVARIANT: fork PRs, tag pushes, reruns, manuals, schedules, and disabled reuse never query or reuse proof."""
    repo, base_sha, head_sha = _init_repo(tmp_path)
    receipt = _compute_receipt(repo, head_sha, INPUT_PATHS)
    matching_push = [
        {
            "id": 400,
            "head_sha": head_sha,
            "head_branch": "main",
            "event": "push",
            "status": "completed",
            "conclusion": "success",
            "run_attempt": 1,
            "created_at": _iso(NOW_MS - 300_000),
            "updated_at": _iso(NOW_MS - 300_000),
        }
    ]
    event_name = "pull_request"
    ref = "refs/pull/70/merge"
    attempt = 1
    allow_reuse = "true"
    reuse_after_merge = "true"
    input_paths = list(INPUT_PATHS)
    payload: dict[str, object] = {
        "repository": {"default_branch": "main"},
        "pull_request": {
            "number": 70,
            "created_at": _iso(NOW_MS - HOUR_MS),
            "base": {"sha": base_sha, "ref": "main", "repo": {"full_name": "o/r"}},
            "head": {"sha": head_sha, "ref": "feat/unsafe", "repo": {"full_name": "o/r"}},
        },
    }
    if scenario == "fork_pr":
        payload["pull_request"]["head"]["repo"]["full_name"] = "fork-user/r"  # type: ignore[index]
    elif scenario == "rerun_pr":
        attempt = 2
    elif scenario == "rerun_push":
        event_name, ref, attempt, payload = "push", "refs/heads/main", 2, {"repository": {"default_branch": "main"}}
    elif scenario in {"workflow_dispatch", "schedule", "workflow_call"}:
        event_name, ref, payload = scenario, "refs/heads/main", {"repository": {"default_branch": "main"}}
    elif scenario == "tag_push":
        event_name, ref, payload = "push", "refs/tags/v1.45.0", {"repository": {"default_branch": "main"}}
    elif scenario == "push_without_after_merge":
        event_name, ref, reuse_after_merge, payload = "push", "refs/heads/main", "false", {"repository": {"default_branch": "main"}}
    elif scenario == "push_without_input_paths":
        event_name, ref, input_paths, payload = "push", "refs/heads/main", [], {"repository": {"default_branch": "main"}}
    elif scenario == "allow_reuse_false":
        allow_reuse = "false"

    out = _run_action(
        workspace=repo,
        event_name=event_name,
        ref=ref,
        sha=head_sha,
        attempt=attempt,
        lanes={"tests": "Test suite"},
        input_paths=input_paths,
        allow_reuse=allow_reuse,
        reuse_after_merge=reuse_after_merge,
        max_age_hours="168",
        payload=payload,
        push_runs=matching_push,
        jobs_by_run={"400": _lane_jobs(receipt)},
    )
    assert json.loads(out["outputs"]["reused"]) == {}
    decisions = json.loads(out["outputs"]["decisions"])
    assert decisions["tests"]["reason_code"] == expected_code
    assert not any(r in {"pr-runs", "push-runs", "older-push-runs"} or r.startswith("jobs:") for r in out["reads"])


def test_local_inventory_matcher_respects_pin_normalization_and_corrupt_or_missing_objects(tmp_path: Path) -> None:
    """INVARIANT: local pre-filter never excludes pin-normalized retags, release parents, or missing/corrupt commits."""
    repo, _, start_sha = _init_repo(tmp_path)
    write(repo, "uv.lock", "version = 1\n# retag pin rev=v2\n")
    pin_only_sha = commit(repo)
    write(repo, "src/app.py", "VALUE = 42\n")
    code_change_sha = commit(repo)
    write(repo, "pyproject.toml", '[project]\nname = "example"\nversion = "1.0.1"\n')
    release_bump_sha = commit(repo)
    # Restore src/app.py & pyproject.toml to match start_sha while keeping the new uv.lock pin
    # on a commit whose parent (release_bump_sha) has different src/app.py.
    write(repo, "src/app.py", "VALUE = 2\n")
    write(repo, "pyproject.toml", '[project]\nname = "example"\nversion = "1.0.0"\n')
    retag_detached_sha = commit(repo)

    script = r"""
const {localInventoryMatches} = require(process.env.ACTION + '/inputs.cjs');
const cands = JSON.parse(process.env.CANDS);
const paths = JSON.parse(process.env.PATHS);
(async () => {
  const exact = await localInventoryMatches(process.env.TARGET, paths, cands, {ignorePinFiles: false});
  const normalized = await localInventoryMatches(process.env.TARGET, paths, cands, {ignorePinFiles: true});
  console.log(JSON.stringify({exact: Object.fromEntries(exact), normalized: Object.fromEntries(normalized)}));
})();
"""
    missing_sha = "9" * 40
    result = subprocess.run(
        ["node", "-e", script],
        capture_output=True,
        text=True,
        check=True,
        env={
            **os.environ,
            "ACTION": str(ACTION),
            "GITHUB_WORKSPACE": str(repo),
            "TARGET": start_sha,
            "PATHS": json.dumps(INPUT_PATHS),
            "CANDS": json.dumps([start_sha, pin_only_sha, code_change_sha, release_bump_sha, retag_detached_sha, missing_sha]),
        },
    )
    parsed = json.loads(result.stdout)
    assert parsed["exact"][start_sha] == "match"
    # pin_only_sha's first parent IS start_sha, so release-only safety keeps it as 'match'.
    assert parsed["exact"][pin_only_sha] == "match"
    assert parsed["exact"][code_change_sha] == "mismatch"
    assert parsed["exact"][release_bump_sha] == "mismatch"
    # retag_detached_sha differs ONLY on uv.lock and its parent differs on src/app.py:
    # exact mode excludes it, while ignorePinFiles=True (DEPENDENCY_TOKEN) keeps it as 'match'.
    assert parsed["exact"][retag_detached_sha] == "mismatch"
    assert parsed["normalized"][retag_detached_sha] == "match"
    assert parsed["exact"][missing_sha] == "unknown"

    # Corrupting a local loose object must fail SHA-1 verification and fall back safely (null -> no exclusion).
    loose = repo / ".git" / "objects" / code_change_sha[:2] / code_change_sha[2:]
    loose.chmod(0o600)
    loose.write_bytes(zlib.compress(b"commit 4\0evil"))
    corrupt_check = subprocess.run(
        [
            "node",
            "-e",
            "const {localInventoryMatches}=require(process.env.ACTION+'/inputs.cjs');"
            "localInventoryMatches(process.env.TARGET, JSON.parse(process.env.PATHS), [process.env.CORRUPT])"
            ".then(v => console.log(JSON.stringify(v)));",
        ],
        capture_output=True,
        text=True,
        check=True,
        env={
            **os.environ,
            "ACTION": str(ACTION),
            "GITHUB_WORKSPACE": str(repo),
            "TARGET": start_sha,
            "PATHS": json.dumps(INPUT_PATHS),
            "CORRUPT": code_change_sha,
        },
    )
    assert json.loads(corrupt_check.stdout) is None


def test_jobs_api_outage_reports_unavailable_not_contradictory_failure(tmp_path: Path) -> None:
    """INVARIANT: a jobs-API 502 keeps the refusal barrier without falsely claiming a test failure."""
    repo, base_sha, head_sha = _init_repo(tmp_path)
    receipt = _compute_receipt(repo, head_sha, INPUT_PATHS)
    pr_payload = {
        "repository": {"default_branch": "main"},
        "pull_request": {
            "number": 81,
            "created_at": _iso(NOW_MS - 10 * HOUR_MS),
            "base": {"sha": base_sha, "ref": "main", "repo": {"full_name": "o/r"}},
            "head": {"sha": head_sha, "ref": "feat/outage", "repo": {"full_name": "o/r"}},
        },
    }
    pr_runs = [
        {
            "id": 501,
            "head_sha": head_sha,
            "head_branch": "feat/outage",
            "event": "pull_request",
            "status": "completed",
            "conclusion": "success",
            "run_attempt": 1,
            "pull_requests": [{"number": 81}],
            "updated_at": _iso(NOW_MS - 5 * HOUR_MS),
        },
        {
            "id": 502,
            "head_sha": head_sha,
            "head_branch": "feat/outage",
            "event": "pull_request",
            "status": "completed",
            "conclusion": "success",
            "run_attempt": 1,
            "pull_requests": [{"number": 81}],
            "updated_at": _iso(NOW_MS - 1 * HOUR_MS),
        },
    ]
    out = _run_action(
        workspace=repo,
        event_name="pull_request",
        ref="refs/pull/81/merge",
        sha=head_sha,
        lanes={"tests": "Test suite"},
        max_age_hours="168",
        payload=pr_payload,
        pr_runs=pr_runs,
        jobs_by_run={"501": _lane_jobs(receipt)},
        fail_jobs_run_id=502,
    )
    assert json.loads(out["outputs"]["reused"]) == {}
    decision = json.loads(out["outputs"]["decisions"])["tests"]
    assert decision["reason_code"] == "unavailable_pr_evidence"
    assert "502" in decision["sources"]["pull_request"]["detail"]


def test_invalid_max_age_hours_on_push_makes_zero_api_calls(tmp_path: Path) -> None:
    """INVARIANT: invalid max-age-hours on a branch push skips proofTarget and emits the push's own receipt."""
    repo, _, head_sha = _init_repo(tmp_path)
    receipt = _compute_receipt(repo, head_sha, INPUT_PATHS)
    out = _run_action(
        workspace=repo,
        event_name="push",
        ref="refs/heads/main",
        sha=head_sha,
        lanes={"tests": "Test suite"},
        reuse_after_merge="true",
        reuse_version_only_release="true",
        max_age_hours="999",
    )
    assert json.loads(out["outputs"]["reused"]) == {}
    assert out["outputs"]["receipt"] == receipt
    assert out["outputs"]["release-only"] is False
    assert json.loads(out["outputs"]["decisions"])["tests"]["reason_code"] == "invalid_max_age_hours"
    assert out["reads"] == []


@pytest.mark.parametrize(
    ("variant", "expected_code"),
    [
        ("no_pr", "no_merged_pr"),
        ("fork_pr", "fork_merged_pr"),
        ("prior_failed_push", "push_contradiction"),
    ],
)
def test_post_merge_push_reports_specific_merged_pr_skip_reason(tmp_path: Path, variant: str, expected_code: str) -> None:
    """Post-merge push without a qualifying merged PR propagates the exact merged-PR reason into decisions."""
    repo, base_sha, merge_sha = _init_repo(tmp_path)
    associated: dict[str, list[dict[str, object]]] = {}
    details: dict[str, dict[str, object]] = {}
    push_runs: list[dict[str, object]] = []
    if variant == "fork_pr":
        associated = {merge_sha: [{"number": 90}]}
        details = {
            "90": {
                "number": 90,
                "merged": True,
                "merge_commit_sha": merge_sha,
                "base": {"sha": base_sha, "ref": "main", "repo": {"full_name": "o/r"}},
                "head": {"sha": merge_sha, "ref": "feat", "repo": {"full_name": "fork-owner/r"}},
            }
        }
    elif variant == "prior_failed_push":
        push_runs = [
            {
                "id": 600,
                "head_sha": merge_sha,
                "head_branch": "main",
                "event": "push",
                "status": "completed",
                "conclusion": "failure",
                "run_attempt": 1,
                "created_at": _iso(NOW_MS - 10 * 60_000),
                "updated_at": _iso(NOW_MS - 10 * 60_000),
            }
        ]
    out = _run_action(
        workspace=repo,
        event_name="push",
        ref="refs/heads/main",
        sha=merge_sha,
        lanes={"tests": "Test suite"},
        reuse_after_merge="true",
        max_age_hours="168",
        associated_prs=associated,
        pr_details=details,
        push_runs=push_runs,
    )
    assert json.loads(out["outputs"]["reused"]) == {}
    decision = json.loads(out["outputs"]["decisions"])["tests"]
    assert decision["sources"]["pull_request"]["reason_code"] == expected_code




@pytest.mark.parametrize(("reuse", "code"), [("false", "reuse_disabled"), ("true", "no_lanes_selected")])
def test_early_exit_publishes_decision_without_issuing_receipt(reuse, code):
    import hashlib

    result = _run_action(workspace=None, event_name="pull_request", sha="a" * 40, allow_reuse=reuse,
                         selection_keys=["tests"], selection={"tests": False},
                         selection_report={"lanes": {"tests": False}, "reason": "no affected files"})
    expected_suffix = hashlib.sha256(json.dumps(LANES).encode("utf-8")).hexdigest()[:12]
    assert not result["reads"] and "measurement" not in result
    assert result["outputs"]["lanes-name"] == f"ci-esta-lanes-Unit-tests-{expected_suffix}-1"
    assert {lane["reason_code"] for lane in result["record"]["lanes"]} == {code}
    assert [lane["key"] for lane in result["record"]["lanes"]] == list(LANES)


def test_two_resolve_lane_evidence_calls_in_one_workflow_emit_distinct_lane_artifacts_that_merge(tmp_path: Path) -> None:
    """Two resolve-lane-evidence steps in one run produce distinct suffixed lane artifacts merged by read_lane_record."""
    from datetime import datetime, timezone

    from ci_esta.ci_observability.github import GitHubActionsClient
    from ci_esta.ci_observability.lane_decisions import read_lane_record
    from ci_esta.ci_observability.models import GitHubJobV1, GitHubRunV1
    from tests.ci_observability.builders import artifact

    repo, _base_sha, head_sha = _init_repo(tmp_path)
    first = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=head_sha,
        lanes={"tests": "Test suite"},
        allow_reuse="false",
    )
    second = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=head_sha,
        lanes={"contracts": "Runtime contracts"},
        allow_reuse="false",
    )

    first_name = first["outputs"]["lanes-name"]
    second_name = second["outputs"]["lanes-name"]
    assert first_name != second_name
    assert first_name.startswith("ci-esta-lanes-Unit-tests-") and first_name.endswith("-1")
    assert second_name.startswith("ci-esta-lanes-Unit-tests-") and second_name.endswith("-1")

    now = datetime(2026, 12, 22, tzinfo=timezone.utc)
    run = GitHubRunV1(id=9999, name="Unit tests", run_attempt=1, head_sha=head_sha, created_at=now, status="completed", workflow_id=55)
    jobs = [
        GitHubJobV1(id=1, name="Evidence plan", run_attempt=1, status="completed", conclusion="success"),
        GitHubJobV1(id=2, name="Test suite", run_attempt=1, status="completed", conclusion="success"),
        GitHubJobV1(id=3, name="Runtime contracts", run_attempt=1, status="completed", conclusion="success"),
    ]
    payloads = {
        11: json.dumps(first["record"]).encode("utf-8"),
        12: json.dumps(second["record"]).encode("utf-8"),
    }

    class FakeClient(GitHubActionsClient):
        def __init__(self) -> None:
            self._repository = "o/r"

        def artifact_snapshot(self, run_id: int):
            return [
                artifact(11, run_id).model_copy(update={"name": first_name}),
                artifact(12, run_id).model_copy(update={"name": second_name}),
            ]

        def read_single_file_artifact(self, artifact_id: int) -> bytes:
            return payloads[artifact_id]

    merged = read_lane_record(FakeClient(), run, jobs, [])
    assert merged is not None
    assert [(lane.key, lane.job_name) for lane in merged.lanes] == [
        ("tests", "Test suite"),
        ("contracts", "Runtime contracts"),
    ]
