"""End-to-end and control tests for per-lane input scoping in resolve-lane-evidence."""

from __future__ import annotations

import base64
import json
import os
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from ci_esta.ci_observability.lane_decisions import LaneRecord
from ci_esta.measurements import ReuseMeasurement
from tests.testing.git_repo import commit, write

ROOT = Path(__file__).resolve().parents[1]
ACTION = ROOT / "actions/resolve-lane-evidence"
STRICT_FAKE = ROOT / "tests/ci/github_rest_fake.cjs"

NOW_MS = 1_797_861_605_723  # 2026-12-21T14:00:05.723Z
HOUR_MS = 3_600_000
SHARED_LANES = {"studio": "Studio", "docker": "Docker"}
SHARED_LANES_CONFIG = {
    "global_inputs": ["package.json"],
    "lanes": {
        "studio": {"inputs": ["frontend/studio/**"]},
        "docker": {"inputs": ["Dockerfile"]},
    },
}


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _git(repo: Path, *args: str) -> bytes:
    return subprocess.check_output(["git", "-C", str(repo), *args], stderr=subprocess.PIPE)


def _export_git_objects(repo: Path) -> dict[str, object]:
    objects: dict[str, object] = {}
    for line in _git(repo, "rev-list", "--objects", "--all").decode().splitlines():
        sha = line.split()[0]
        kind = _git(repo, "cat-file", "-t", sha).decode().strip()
        raw = _git(repo, "cat-file", kind, sha)
        if kind == "commit":
            headers = raw.decode().split("\n\n", 1)[0].splitlines()
            objects[sha] = {
                "tree": {"sha": headers[0].split()[1]},
                "parents": [{"sha": h.split()[1]} for h in headers if h.startswith("parent ")],
            }
        elif kind == "tree":
            entries = []
            for entry in _git(repo, "ls-tree", "-z", sha).split(b"\0"):
                if entry:
                    metadata, name = entry.split(b"\t", 1)
                    mode, entry_type, oid = metadata.decode().split()
                    entries.append({"mode": mode, "type": entry_type, "sha": oid, "path": name.decode()})
            objects[sha] = {"tree": entries, "truncated": False}
        elif kind == "blob":
            objects[sha] = {"content": base64.b64encode(raw).decode(), "encoding": "base64"}
    return objects


def _run_action(
    *,
    workspace: Path | None,
    event_name: str,
    sha: str,
    ref: str = "refs/pull/42/merge",
    attempt: int = 1,
    lanes: dict[str, str] | None = None,
    input_paths: list[str] | None = None,
    lanes_config: str = "",
    lane_input_paths: str = "",
    planned_lanes: str = "",
    lane_keys: dict[str, list[str]] | None = None,
    execution_context: str = "",
    allow_reuse: str = "true",
    reuse_after_merge: str = "false",
    max_age_hours: str = "24",
    payload: dict[str, object] | None = None,
    pr_runs: list[dict[str, object]] | None = None,
    push_runs: list[dict[str, object]] | None = None,
    jobs_by_run: dict[str, list[dict[str, object]]] | None = None,
    associated_prs: dict[str, list[dict[str, object]]] | None = None,
    pr_details: dict[str, dict[str, object]] | None = None,
    git_objects: dict[str, object] | None = None,
    truncate_remote_tree: bool = False,
    now_ms: int = NOW_MS,
) -> dict[str, object]:
    script = yaml.safe_load((ACTION / "action.yml").read_text(encoding="utf-8"))["runs"]["steps"][0]["with"]["script"]
    harness = r"""
const input = JSON.parse(process.env.CASE);
const {strictGithub} = require(process.env.GITHUB_REST_FAKE);
const DateOrig = Date;
Date.now = () => input.nowMs;
const reads = [];
const allRuns = [...(input.prRuns || []), ...(input.pushRuns || [])];
const github = strictGithub({
  git: {
    getCommit: async ({commit_sha}) => {
      reads.push(`git:commit:${commit_sha}`);
      const obj = input.gitObjects?.[commit_sha];
      if (!obj) throw new Error(`remote git commit unavailable: ${commit_sha}`);
      return {data: obj};
    },
    getTree: async ({tree_sha}) => {
      reads.push(`git:tree:${tree_sha}`);
      const obj = input.gitObjects?.[tree_sha];
      if (!obj) throw new Error(`remote git tree unavailable: ${tree_sha}`);
      return {data: input.truncateRemoteTree ? {...obj, truncated: true} : obj};
    },
    getBlob: async ({file_sha}) => {
      reads.push(`git:blob:${file_sha}`);
      const obj = input.gitObjects?.[file_sha];
      if (!obj) throw new Error(`remote git blob unavailable: ${file_sha}`);
      return {data: obj};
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
      if (args.event === 'push' && args.head_sha) {
        const matched = (input.pushRuns || []).filter((r) => r.head_sha === args.head_sha);
        return {data: {total_count: matched.length, workflow_runs: matched.map((r) => ({workflow_id: 55, ...r}))}};
      }
      if (args.event === 'push') {
        const list = args.created?.startsWith('<') ? [] : (input.pushRuns || []);
        return {data: {total_count: list.length, workflow_runs: list.map((r) => ({workflow_id: 55, ...r}))}};
      }
      const list = input.prRuns || [];
      return {data: {total_count: list.length, workflow_runs: list.map((r) => ({workflow_id: 55, ...r}))}};
    },
    listJobsForWorkflowRun: async ({run_id}) => {
      reads.push(`jobs:${run_id}`);
      return {data: {jobs: (input.jobsByRun[String(run_id)] || []).map((j, i) => ({id: run_id * 100 + i, ...j}))}};
    },
  },
  checks: {
    listForRef: async ({ref}) => {
      reads.push(`checks:${ref}`);
      return {data: {check_runs: []}};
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
                    "jobsByRun": jobs_by_run or {},
                    "associatedPrs": associated_prs or {},
                    "prDetails": pr_details or {},
                    "gitObjects": git_objects or {},
                    "truncateRemoteTree": truncate_remote_tree,
                }
            ),
            "GITHUB_ACTION_PATH": str(ACTION),
            "GITHUB_REST_FAKE": str(STRICT_FAKE),
            "GITHUB_WORKSPACE": str(workspace) if workspace else "",
            "GITHUB_RUN_ATTEMPT": str(attempt),
            "GITHUB_JOB": "plan",
            "GITHUB_WORKFLOW": "CI",
            "PLANNER_JOB": "Evidence plan",
            "RUNNER_TEMP": tmp,
            "TESTED_MERGE_SHA": sha,
            "ALLOW_REUSE": allow_reuse,
            "EVIDENCE_MAX_AGE_HOURS": max_age_hours,
            "EVIDENCE_LANES": json.dumps(lanes if lanes is not None else SHARED_LANES),
            "EVIDENCE_INPUT_PATHS": json.dumps(input_paths if input_paths is not None else []),
            "EVIDENCE_LANES_CONFIG": lanes_config,
            "EVIDENCE_LANE_INPUT_PATHS": lane_input_paths,
            "EVIDENCE_EXECUTION_CONTEXT": execution_context,
            "PLANNED_LANES": planned_lanes,
            "LANE_KEYS": json.dumps(lane_keys or {}),
            "REUSE_AFTER_MERGE": reuse_after_merge,
            "REUSE_VERSION_ONLY_RELEASE": "false",
            "SELECTION_KEYS": "[]",
            "SELECTION": "{}",
            "SELECTION_OUTCOME": "success",
            "SELECTION_REPORT": "",
            "DEPENDENCY_TOKEN": "",
        }
        completed = subprocess.run(["node", "-e", harness], capture_output=True, text=True, env=env)
        assert completed.returncode == 0, completed.stderr
        result = json.loads(completed.stdout)
        outputs = result["outputs"]
        if "lanes-path" in outputs:
            result["record"] = json.loads(Path(outputs["lanes-path"]).read_bytes())
        if "measurement-path" in outputs:
            result["measurement"] = json.loads(Path(outputs["measurement-path"]).read_bytes())
        return result


def _init_shared_repo(tmp_path: Path) -> tuple[Path, str, str, str, str, str]:
    """Create the shared 4-commit scenario plus a base commit.

    - base: initial repo before PR
    - c1: initial PR commit with package.json, frontend/studio/app.tsx, Dockerfile, .github/ci-lanes.json
    - c2: edits only frontend/studio/app.tsx (docker unchanged -> docker reuses, studio executes)
    - c3: edits only Dockerfile (docker executes fresh)
    - c4: edits only package.json (both studio and docker execute fresh)
    """
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    write(repo, ".github/ci-lanes.json", json.dumps(SHARED_LANES_CONFIG, indent=2) + "\n")
    write(repo, "package.json", '{"name": "example-app", "version": "1.0.0"}\n')
    write(repo, "frontend/studio/app.tsx", "export const v = 0;\n")
    write(repo, "Dockerfile", "FROM oven/bun:1\n")
    write(repo, "README.md", "# Example App\n")
    base = commit(repo)

    write(repo, "frontend/studio/app.tsx", "export const v = 1;\n")
    c1 = commit(repo)

    write(repo, "frontend/studio/app.tsx", "export const v = 2;\n")
    c2 = commit(repo)

    write(repo, "Dockerfile", "FROM oven/bun:1.2\n")
    c3 = commit(repo)

    write(repo, "package.json", '{"name": "example-app", "version": "1.0.1"}\n')
    c4 = commit(repo)

    return repo, base, c1, c2, c3, c4


def _pr_payload(base_sha: str, head_sha: str, *, number: int = 42, ref: str = "feat/studio") -> dict[str, object]:
    return {
        "repository": {"default_branch": "main"},
        "pull_request": {
            "number": number,
            "created_at": _iso(NOW_MS - 10 * HOUR_MS),
            "base": {"sha": base_sha, "ref": "main", "repo": {"full_name": "o/r"}},
            "head": {"sha": head_sha, "ref": ref, "repo": {"full_name": "o/r"}},
        },
    }


def _pr_run(run_id: int, head_sha: str, *, age_hours: float, number: int = 42, ref: str = "feat/studio") -> dict[str, object]:
    ts = _iso(int(NOW_MS - age_hours * HOUR_MS))
    return {
        "id": run_id,
        "head_sha": head_sha,
        "head_branch": ref,
        "event": "pull_request",
        "status": "completed",
        "conclusion": "success",
        "run_attempt": 1,
        "pull_requests": [{"number": number}],
        "created_at": _iso(int(NOW_MS - age_hours * HOUR_MS - 30_000)),
        "updated_at": ts,
    }


def _passing_jobs(receipts_by_lane: dict[str, str], *, completed_at: str) -> list[dict[str, object]]:
    return [
        {
            "name": SHARED_LANES[lane_key],
            "conclusion": "success",
            "started_at": _iso(NOW_MS - 5 * HOUR_MS),
            "completed_at": completed_at,
            "steps": [{"name": receipt, "conclusion": "success"}],
        }
        for lane_key, receipt in receipts_by_lane.items()
    ]


def test_shared_example_positive_reuse_and_negative_controls(tmp_path: Path) -> None:
    """Shared example + Negative Controls 1 & 2 against the real action.yml script."""
    repo, base, c1, c2, c3, c4 = _init_shared_repo(tmp_path)

    # Commit 1: first run computes per-lane receipts and executes both lanes.
    out_c1 = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c1,
        lanes_config=".github/ci-lanes.json",
        payload=_pr_payload(base, c1),
    )
    receipts_c1 = json.loads(out_c1["outputs"]["receipts"])
    assert set(receipts_c1) == {"studio", "docker"}
    assert receipts_c1["studio"].startswith("Validated inputs ")
    assert receipts_c1["docker"].startswith("Validated inputs ")
    assert receipts_c1["studio"] != receipts_c1["docker"]
    # Multiple distinct receipts never expose a misleading shared single receipt.
    assert out_c1["outputs"]["receipt"] == ""
    assert json.loads(out_c1["outputs"]["reused"]) == {}
    assert json.loads(out_c1["outputs"]["matrix"]) == ["studio", "docker"]

    # Record Commit 1 as a passing PR run for both studio and docker.
    run_c1 = _pr_run(101, c1, age_hours=3)
    jobs_c1 = _passing_jobs(receipts_c1, completed_at=run_c1["updated_at"])

    # Positive reuse: Commit 2 edits only frontend/studio/app.tsx -> reuse docker, execute studio!
    out_c2 = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c2,
        lanes_config=".github/ci-lanes.json",
        planned_lanes='{"studio":true,"docker":true}',
        lane_keys={"studio": ["studio"], "docker": ["docker"]},
        payload=_pr_payload(base, c2),
        pr_runs=[run_c1],
        jobs_by_run={"101": jobs_c1},
    )
    receipts_c2 = json.loads(out_c2["outputs"]["receipts"])
    assert receipts_c2["docker"] == receipts_c1["docker"]
    assert receipts_c2["studio"] != receipts_c1["studio"]
    assert json.loads(out_c2["outputs"]["reused"]) == {"docker": True}
    assert json.loads(out_c2["outputs"]["matrix"]) == ["studio"]
    assert json.loads(out_c2["outputs"]["admitted-lanes"]) == {"studio": True, "docker": False}
    decisions_c2 = json.loads(out_c2["outputs"]["decisions"])
    assert decisions_c2["docker"]["decision"] == "reused"
    assert decisions_c2["docker"]["reason_code"] == "reused_pr_proof"
    assert decisions_c2["docker"]["provenance"]["run_id"] == 101
    assert decisions_c2["studio"]["decision"] == "execute"
    assert decisions_c2["studio"]["reason_code"] == "receipt_mismatch"
    # Verify structured observability artifacts validate cleanly.
    LaneRecord.model_validate(out_c2["record"])
    ReuseMeasurement.model_validate(out_c2["measurement"])

    # Record Commit 2's Studio pass (Docker was skipped on Commit 2).
    run_c2 = _pr_run(102, c2, age_hours=2)
    jobs_c2 = [
        {
            "name": "Studio",
            "conclusion": "success",
            "started_at": _iso(NOW_MS - 2 * HOUR_MS - 10_000),
            "completed_at": run_c2["updated_at"],
            "steps": [{"name": receipts_c2["studio"], "conclusion": "success"}],
        },
        {"name": "Docker", "conclusion": "skipped", "steps": []},
    ]

    # Negative control 1: Commit 3 edits Dockerfile -> docker MUST execute fresh (studio still reuses c2).
    out_c3 = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c3,
        lanes_config=".github/ci-lanes.json",
        payload=_pr_payload(base, c3),
        pr_runs=[run_c2, run_c1],
        jobs_by_run={"101": jobs_c1, "102": jobs_c2},
    )
    receipts_c3 = json.loads(out_c3["outputs"]["receipts"])
    assert receipts_c3["docker"] != receipts_c1["docker"]
    assert receipts_c3["studio"] == receipts_c2["studio"]
    assert json.loads(out_c3["outputs"]["reused"]) == {"studio": True}
    assert json.loads(out_c3["outputs"]["matrix"]) == ["docker"]
    decisions_c3 = json.loads(out_c3["outputs"]["decisions"])
    assert decisions_c3["docker"]["decision"] == "execute"
    assert decisions_c3["studio"]["decision"] == "reused"
    assert decisions_c3["studio"]["provenance"]["run_id"] == 102

    # Record Commit 3's Docker pass.
    run_c3 = _pr_run(103, c3, age_hours=1)
    jobs_c3 = _passing_jobs({"docker": receipts_c3["docker"]}, completed_at=run_c3["updated_at"])

    # Negative control 2: Commit 4 edits package.json (global input) -> BOTH studio and docker execute fresh!
    out_c4 = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c4,
        lanes_config=".github/ci-lanes.json",
        payload=_pr_payload(base, c4),
        pr_runs=[run_c3, run_c2, run_c1],
        jobs_by_run={"101": jobs_c1, "102": jobs_c2, "103": jobs_c3},
    )
    receipts_c4 = json.loads(out_c4["outputs"]["receipts"])
    assert receipts_c4["studio"] not in {receipts_c1["studio"], receipts_c2["studio"], receipts_c3["studio"]}
    assert receipts_c4["docker"] not in {receipts_c1["docker"], receipts_c2["docker"], receipts_c3["docker"]}
    assert json.loads(out_c4["outputs"]["reused"]) == {}
    assert json.loads(out_c4["outputs"]["matrix"]) == ["studio", "docker"]
    decisions_c4 = json.loads(out_c4["outputs"]["decisions"])
    assert decisions_c4["studio"]["decision"] == "execute"
    assert decisions_c4["docker"]["decision"] == "execute"


@pytest.mark.parametrize(
    ("config_path", "config_content", "expected_code"),
    [
        (".github/missing-lanes.json", None, "missing_lanes_config"),
        ("../outside.json", None, "invalid_lanes_config"),
        ("/etc/passwd", None, "invalid_lanes_config"),
        (".github/ci-lanes.json", "{not valid json", "invalid_lanes_config"),
        (".github/ci-lanes.json", "[]", "invalid_lanes_config"),
        (".github/ci-lanes.json", json.dumps({"global_inputs": ["package.json"], "lanes": {}}), "invalid_lanes_config"),
        (
            ".github/ci-lanes.json",
            json.dumps({"global_inputs": "package.json", "lanes": {"docker": {"inputs": ["Dockerfile"]}}}),
            "invalid_lanes_config",
        ),
        (
            ".github/ci-lanes.json",
            json.dumps({"global_inputs": ["package.json"], "lanes": {"docker": {"inputs": ["../escape"]}}}),
            "invalid_lanes_config",
        ),
        (
            ".github/ci-lanes.json",
            json.dumps({"global_inputs": ["package.json"], "lanes": {"docker": {"inputs": []}}}),
            "invalid_lanes_config",
        ),
    ],
    ids=[
        "missing-file",
        "path-traversal",
        "absolute-path",
        "invalid-json",
        "non-object-json",
        "empty-lanes",
        "non-array-global-inputs",
        "traversal-pattern",
        "empty-lane-inputs",
    ],
)
def test_negative_control_invalid_or_missing_lanes_config_fails_closed(
    tmp_path: Path, config_path: str, config_content: str | None, expected_code: str
) -> None:
    """Negative control 3: invalid or missing lanes-config fails closed with 0 discovery calls."""
    repo, base, c1, _, _, _ = _init_shared_repo(tmp_path)
    target_sha = c1
    if config_content is not None:
        write(repo, ".github/ci-lanes.json", config_content)
        target_sha = commit(repo)

    out = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=target_sha,
        lanes_config=config_path,
        payload=_pr_payload(base, target_sha),
        pr_runs=[_pr_run(101, target_sha, age_hours=1)],
    )
    assert json.loads(out["outputs"]["reused"]) == {}
    assert out["outputs"]["receipt"] == ""
    assert json.loads(out["outputs"]["receipts"]) == {}
    assert json.loads(out["outputs"]["matrix"]) == ["studio", "docker"]
    decisions = json.loads(out["outputs"]["decisions"])
    for key in SHARED_LANES:
        assert decisions[key]["decision"] == "execute"
        assert decisions[key]["reason_code"] == expected_code
    assert out["reads"] == []
    LaneRecord.model_validate(out["record"])


@pytest.mark.parametrize(
    "raw_lane_input_paths",
    [
        "{broken-json",
        "[]",
        '"Dockerfile"',
        '{"docker": "Dockerfile"}',
        '{"docker": ["../Dockerfile"]}',
        '{"docker": ["/etc/passwd"]}',
        '{"docker": ["!Dockerfile"]}',
        '{"docker": ["a\\\\b"]}',
    ],
    ids=[
        "invalid-json",
        "array-root",
        "string-root",
        "non-array-lane",
        "traversal",
        "absolute",
        "negation",
        "backslash",
    ],
)
def test_malformed_lane_input_paths_fails_closed(tmp_path: Path, raw_lane_input_paths: str) -> None:
    repo, base, c1, _, _, _ = _init_shared_repo(tmp_path)
    out = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c1,
        lane_input_paths=raw_lane_input_paths,
        payload=_pr_payload(base, c1),
        pr_runs=[_pr_run(101, c1, age_hours=1)],
    )
    assert json.loads(out["outputs"]["reused"]) == {}
    assert out["outputs"]["receipt"] == ""
    assert json.loads(out["outputs"]["receipts"]) == {}
    decisions = json.loads(out["outputs"]["decisions"])
    assert all(decisions[k]["reason_code"] == "invalid_lane_input_paths" for k in SHARED_LANES)
    assert out["reads"] == []


def test_backward_compatibility_omitting_per_lane_inputs(tmp_path: Path) -> None:
    """Backward compatibility control: omitting lanes-config and lane-input-paths keeps exact receipt & reuse."""
    repo, base, c1, _, _, _ = _init_shared_repo(tmp_path)
    # Compute legacy receipt directly from inputs.cjs to prove byte-identical format.
    expected_script = r"""
const {inventoryIdentity, validationReceipt} = require(process.env.ACTION + '/inputs.cjs');
const {strictGithub} = require(process.env.FAKE);
inventoryIdentity(strictGithub({git: {}}), null, {owner:'o', repo:'r'}, process.env.SHA, ['package.json', 'Dockerfile'])
  .then((id) => process.stdout.write(validationReceipt(id, '')));
"""
    expected = subprocess.run(
        ["node", "-e", expected_script],
        capture_output=True,
        text=True,
        check=True,
        env={
            **os.environ,
            "ACTION": str(ACTION),
            "FAKE": str(STRICT_FAKE),
            "GITHUB_WORKSPACE": str(repo),
            "SHA": c1,
        },
    ).stdout.strip()

    run_c1 = _pr_run(201, c1, age_hours=1)
    jobs_c1 = _passing_jobs({"studio": expected, "docker": expected}, completed_at=run_c1["updated_at"])

    for raw_overrides in ("", "{}"):
        out = _run_action(
            workspace=repo,
            event_name="pull_request",
            sha=c1,
            input_paths=["package.json", "Dockerfile"],
            lanes_config="",
            lane_input_paths=raw_overrides,
            payload=_pr_payload(base, c1),
            pr_runs=[run_c1],
            jobs_by_run={"201": jobs_c1},
        )
        assert out["outputs"]["receipt"] == expected
        assert json.loads(out["outputs"]["receipts"]) == {"studio": expected, "docker": expected}
        assert json.loads(out["outputs"]["reused"]) == {"studio": True, "docker": True}
        LaneRecord.model_validate(out["record"])
        ReuseMeasurement.model_validate(out["measurement"])


def test_lane_input_paths_standalone_and_merged_with_lanes_config(tmp_path: Path) -> None:
    """lane-input-paths works standalone with input-paths and merges additively with lanes-config."""
    repo, base, c1, c2, _, _ = _init_shared_repo(tmp_path)
    write(repo, "render.yaml", "services: []\n")
    write(repo, "bun.lock", "lock-v1\n")
    c_init = commit(repo)

    # Standalone lane-input-paths + input-paths (no lanes-config).
    standalone_overrides = json.dumps({"studio": ["frontend/studio/**"], "docker": ["Dockerfile"]})
    out_init = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c_init,
        input_paths=["package.json"],
        lane_input_paths=standalone_overrides,
        payload=_pr_payload(base, c_init),
    )
    receipts_init = json.loads(out_init["outputs"]["receipts"])

    # Edit frontend/studio/nested/Button.tsx -> studio changes, docker reuses.
    write(repo, "frontend/studio/nested/Button.tsx", "export const Button = () => null;\n")
    c_studio = commit(repo)
    run_init = _pr_run(301, c_init, age_hours=2)
    out_studio = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c_studio,
        input_paths=["package.json"],
        lane_input_paths=standalone_overrides,
        payload=_pr_payload(base, c_studio),
        pr_runs=[run_init],
        jobs_by_run={"301": _passing_jobs(receipts_init, completed_at=run_init["updated_at"])},
    )
    assert json.loads(out_studio["outputs"]["reused"]) == {"docker": True}

    # Merged: lanes-config + input-paths (bun.lock) + lane-input-paths (docker -> render.yaml).
    merged_before = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c_studio,
        input_paths=["bun.lock"],
        lanes_config=".github/ci-lanes.json",
        lane_input_paths='{"docker": ["render.yaml"]}',
        payload=_pr_payload(base, c_studio),
    )
    receipts_before = json.loads(merged_before["outputs"]["receipts"])

    # Edit render.yaml -> only docker invalidates.
    write(repo, "render.yaml", "services:\n  - name: web\n")
    c_render = commit(repo)
    run_before = _pr_run(302, c_studio, age_hours=1)
    out_render = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c_render,
        input_paths=["bun.lock"],
        lanes_config=".github/ci-lanes.json",
        lane_input_paths='{"docker": ["render.yaml"]}',
        payload=_pr_payload(base, c_render),
        pr_runs=[run_before],
        jobs_by_run={"302": _passing_jobs(receipts_before, completed_at=run_before["updated_at"])},
    )
    assert json.loads(out_render["outputs"]["reused"]) == {"studio": True}

    # Edit bun.lock (explicit input-paths) -> both studio and docker invalidate.
    write(repo, "bun.lock", "lock-v2\n")
    c_lock = commit(repo)
    out_lock = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c_lock,
        input_paths=["bun.lock"],
        lanes_config=".github/ci-lanes.json",
        lane_input_paths='{"docker": ["render.yaml"]}',
        payload=_pr_payload(base, c_lock),
        pr_runs=[run_before],
        jobs_by_run={"302": _passing_jobs(receipts_before, completed_at=run_before["updated_at"])},
    )
    assert json.loads(out_lock["outputs"]["reused"]) == {}


def test_missing_git_paths_undeclared_lane_and_unreadable_tree_fail_closed(tmp_path: Path) -> None:
    """Missing Git paths, undeclared lane keys, and truncated/unavailable Git trees fail closed."""
    repo, base, c1, _, _, _ = _init_shared_repo(tmp_path)

    # 1. Lane whose own patterns match 0 files in Git fails closed while valid sibling lane still resolves.
    out_missing_lane_path = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c1,
        input_paths=["package.json"],
        lane_input_paths='{"studio": ["frontend/studio/**"], "docker": ["NonExistentDockerfile"]}',
        payload=_pr_payload(base, c1),
    )
    receipts = json.loads(out_missing_lane_path["outputs"]["receipts"])
    assert receipts["studio"].startswith("Validated inputs ")
    assert receipts["docker"] == ""
    decisions = json.loads(out_missing_lane_path["outputs"]["decisions"])
    assert decisions["docker"]["decision"] == "execute"
    assert decisions["docker"]["reason_code"] == "missing_git_paths"
    LaneRecord.model_validate(out_missing_lane_path["record"])

    # 2. Undeclared lane key never falls back to global_inputs alone.
    out_undeclared = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c1,
        lanes={"studio": "Studio", "mystery": "Mystery"},
        lanes_config=".github/ci-lanes.json",
        payload=_pr_payload(base, c1),
    )
    assert json.loads(out_undeclared["outputs"]["receipts"])["mystery"] == ""
    assert json.loads(out_undeclared["outputs"]["decisions"])["mystery"]["reason_code"] == "missing_lane_inputs"

    # 3. Missing global_inputs paths in Git fails closed for all lanes.
    out_missing_global = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c1,
        input_paths=["does-not-exist.lock"],
        lane_input_paths='{"studio": ["frontend/studio/**"], "docker": ["Dockerfile"]}',
        payload=_pr_payload(base, c1),
    )
    assert json.loads(out_missing_global["outputs"]["reused"]) == {}
    assert json.loads(out_missing_global["outputs"]["receipts"]) == {"studio": "", "docker": ""}
    decisions_global = json.loads(out_missing_global["outputs"]["decisions"])
    assert all(decisions_global[k]["reason_code"] == "missing_git_paths" for k in SHARED_LANES)
    assert out_missing_global["reads"] == []

    # 4. Absent workspace + truncated remote tree fails closed with git_tree_unavailable.
    git_objects = _export_git_objects(repo)
    out_truncated = _run_action(
        workspace=None,
        event_name="pull_request",
        sha=c1,
        lanes_config=".github/ci-lanes.json",
        payload=_pr_payload(base, c1),
        git_objects=git_objects,
        truncate_remote_tree=True,
    )
    assert json.loads(out_truncated["outputs"]["reused"]) == {}
    assert json.loads(out_truncated["outputs"]["receipts"]) == {}
    decisions_trunc = json.loads(out_truncated["outputs"]["decisions"])
    assert all(decisions_trunc[k]["reason_code"] == "git_tree_unavailable" for k in SHARED_LANES)


def test_remote_api_fallback_matches_local_git_and_ignores_dirty_working_tree(tmp_path: Path) -> None:
    """Remote GitHub Git API fallback yields byte-identical receipts; dirty working files are ignored."""
    repo, base, c1, _, _, _ = _init_shared_repo(tmp_path)
    git_objects = _export_git_objects(repo)

    # Dirty working tree edits to Dockerfile and .github/ci-lanes.json must not alter committed receipts.
    (repo / "Dockerfile").write_text("DIRTY UNCOMMITTED CHANGE\n", encoding="utf-8")
    (repo / ".github/ci-lanes.json").write_text("{corrupt uncommitted json", encoding="utf-8")

    local_out = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c1,
        lanes_config=".github/ci-lanes.json",
        payload=_pr_payload(base, c1),
    )
    remote_out = _run_action(
        workspace=None,
        event_name="pull_request",
        sha=c1,
        lanes_config=".github/ci-lanes.json",
        payload=_pr_payload(base, c1),
        git_objects=git_objects,
    )
    assert local_out["outputs"]["receipts"] == remote_out["outputs"]["receipts"]
    # Local Git mode performs zero git:* API reads.
    assert not any(r.startswith("git:") for r in local_out["reads"])
    assert any(r.startswith("git:") for r in remote_out["reads"])


def test_default_branch_proof_and_reuse_after_merge_with_per_lane_local_prefilter(tmp_path: Path) -> None:
    """Default-branch push proof reuses unchanged docker and locally filters mismatched studio."""
    repo, base, c1, c2, _, _ = _init_shared_repo(tmp_path)

    # Commit 1 passed on default branch `main`.
    c1_out = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c1,
        lanes_config=".github/ci-lanes.json",
        payload=_pr_payload(base, c1),
    )
    receipts_c1 = json.loads(c1_out["outputs"]["receipts"])
    main_run = {
        "id": 501,
        "head_sha": c1,
        "head_branch": "main",
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "run_attempt": 1,
        "created_at": _iso(NOW_MS - 3 * HOUR_MS),
        "updated_at": _iso(NOW_MS - 3 * HOUR_MS),
    }

    # PR on Commit 2 (only studio changed): docker reuses default-branch run 501; studio skips locally!
    pr_out = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c2,
        lanes_config=".github/ci-lanes.json",
        payload=_pr_payload(base, c2),
        push_runs=[main_run],
        jobs_by_run={"501": _passing_jobs(receipts_c1, completed_at=main_run["updated_at"])},
    )
    assert json.loads(pr_out["outputs"]["reused"]) == {"docker": True}
    decisions = json.loads(pr_out["outputs"]["decisions"])
    assert decisions["docker"]["reason_code"] == "reused_default_branch_proof"
    assert decisions["docker"]["provenance"]["run_id"] == 501
    assert decisions["studio"]["decision"] == "execute"
    assert decisions["studio"]["sources"]["default_branch"]["reason_code"] == "inputs_mismatch_local"

    # Post-merge push on main with reuse-after-merge='true' and empty input-paths still works with lanes-config!
    receipts_c2 = json.loads(pr_out["outputs"]["receipts"])
    pr_c2_run = _pr_run(601, c2, age_hours=1)
    pr_c2_jobs = [
        {
            "name": "Evidence plan",
            "conclusion": "success",
            "steps": [{"name": f"PR evidence #42 head {c2}", "conclusion": "success"}],
        },
        *_passing_jobs(receipts_c2, completed_at=pr_c2_run["updated_at"]),
    ]
    pr_c2_run["pull_requests"] = []
    push_out = _run_action(
        workspace=repo,
        event_name="push",
        ref="refs/heads/main",
        sha=c2,
        lanes_config=".github/ci-lanes.json",
        reuse_after_merge="true",
        pr_runs=[pr_c2_run],
        jobs_by_run={"601": pr_c2_jobs},
        associated_prs={c2: [{"number": 42}]},
        pr_details={
            "42": {
                "number": 42,
                "merged": True,
                "merge_commit_sha": c2,
                "created_at": _iso(NOW_MS - 10 * HOUR_MS),
                "base": {"sha": base, "ref": "main", "repo": {"full_name": "o/r"}},
                "head": {"sha": c2, "ref": "feat/studio", "repo": {"full_name": "o/r"}},
            }
        },
    )
    assert json.loads(push_out["outputs"]["reused"]) == {"studio": True, "docker": True}


def test_unrelated_file_chmod_and_execution_context_in_per_lane_mode(tmp_path: Path) -> None:
    """Unrelated files preserve both receipts; chmod +x and execution-context invalidate receipts."""
    repo, base, _, _, _, c4 = _init_shared_repo(tmp_path)
    out_c4 = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c4,
        lanes_config=".github/ci-lanes.json",
        payload=_pr_payload(base, c4),
    )
    receipts_c4 = json.loads(out_c4["outputs"]["receipts"])

    # Edit README.md on top of c4 (outside both studio and docker) -> both receipts stay identical.
    write(repo, "README.md", "# Example App updated\n")
    c_docs = commit(repo)
    out_docs = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c_docs,
        lanes_config=".github/ci-lanes.json",
        payload=_pr_payload(base, c_docs),
    )
    assert json.loads(out_docs["outputs"]["receipts"]) == receipts_c4

    # Mode change (+x) on Dockerfile -> docker receipt changes, studio stays identical.
    (repo / "Dockerfile").chmod(0o755)
    c_chmod = commit(repo)
    out_chmod = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c_chmod,
        lanes_config=".github/ci-lanes.json",
        payload=_pr_payload(base, c_chmod),
    )
    receipts_chmod = json.loads(out_chmod["outputs"]["receipts"])
    assert receipts_chmod["studio"] == receipts_c4["studio"]
    assert receipts_chmod["docker"] != receipts_c4["docker"]

    # Execution context change -> both receipts change.
    out_ctx = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c4,
        lanes_config=".github/ci-lanes.json",
        execution_context="subset-a",
        payload=_pr_payload(base, c4),
    )
    receipts_ctx = json.loads(out_ctx["outputs"]["receipts"])
    assert receipts_ctx["studio"] != receipts_c4["studio"]
    assert receipts_ctx["docker"] != receipts_c4["docker"]


def test_lane_keys_reverse_mapping_unaffected_by_and_zero_dir_glob(tmp_path: Path) -> None:
    """Matrix evidence keys map via lane-keys, unaffected_by fails closed, and **/ matches 0+ dirs."""
    repo, base, c1, c2, _, _ = _init_shared_repo(tmp_path)
    # 1. Matrix evidence keys studio_linux & studio_mac map to planner lane `studio` via lane-keys.
    matrix_lanes = {"studio_linux": "Studio (Linux)", "studio_mac": "Studio (macOS)", "docker": "Docker"}
    lane_keys = {"studio": ["studio_linux", "studio_mac"], "docker": ["docker"]}
    out_c1 = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c1,
        lanes=matrix_lanes,
        lanes_config=".github/ci-lanes.json",
        lane_keys=lane_keys,
        payload=_pr_payload(base, c1),
    )
    receipts_c1 = json.loads(out_c1["outputs"]["receipts"])
    assert receipts_c1["studio_linux"] == receipts_c1["studio_mac"]
    assert receipts_c1["studio_linux"] != receipts_c1["docker"]

    # 2. Zero-directory `**/` glob (frontend/studio/**/*.tsx) matches direct child app.tsx.
    out_glob = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c2,
        input_paths=["package.json"],
        lane_input_paths='{"studio": ["frontend/studio/**/*.tsx"], "docker": ["Dockerfile"]}',
        payload=_pr_payload(base, c2),
    )
    assert json.loads(out_glob["outputs"]["receipts"])["studio"].startswith("Validated inputs ")

    # 3. `unaffected_by` in lanes-config fails closed for that lane rather than under-scoping.
    write(
        repo,
        ".github/ci-lanes.json",
        json.dumps(
            {
                "global_inputs": ["package.json"],
                "lanes": {
                    "studio": {"unaffected_by": ["README.md"]},
                    "docker": {"inputs": ["Dockerfile"]},
                },
            }
        ),
    )
    c_unaffected = commit(repo)
    out_unaffected = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c_unaffected,
        lanes_config=".github/ci-lanes.json",
        payload=_pr_payload(base, c_unaffected),
    )
    decisions = json.loads(out_unaffected["outputs"]["decisions"])
    assert decisions["studio"]["reason_code"] == "unsupported_lane_config"
    assert json.loads(out_unaffected["outputs"]["receipts"])["studio"] == ""
    assert json.loads(out_unaffected["outputs"]["receipts"])["docker"].startswith("Validated inputs ")
    LaneRecord.model_validate(out_unaffected["record"])

    # 4. Missing lanes-config on push with reuse-after-merge='true' makes 0 GitHub API calls.
    out_push_missing = _run_action(
        workspace=repo,
        event_name="push",
        ref="refs/heads/main",
        sha=c1,
        lanes_config=".github/missing-lanes.json",
        reuse_after_merge="true",
    )
    assert json.loads(out_push_missing["outputs"]["reused"]) == {}
    assert out_push_missing["reads"] == []
    assert all(
        d["reason_code"] == "missing_lanes_config"
        for d in json.loads(out_push_missing["outputs"]["decisions"]).values()
    )


def test_roots_extends_and_rules_fail_closed_in_lanes_config(tmp_path: Path) -> None:
    """Soundness negative controls: test-discovery roots, extends without global_inputs, and rules fail closed."""
    repo, base, _, _, _, _ = _init_shared_repo(tmp_path)

    # 1. Lane declaring test-discovery `roots` must fail closed (cannot hash roots as closed inputs).
    write(
        repo,
        ".github/ci-lanes.json",
        json.dumps(
            {
                "global_inputs": ["package.json"],
                "lanes": {
                    "studio": {"roots": ["frontend/studio"]},
                    "docker": {"inputs": ["Dockerfile"]},
                },
            }
        ),
    )
    c_roots = commit(repo)
    out_roots = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c_roots,
        lanes_config=".github/ci-lanes.json",
        payload=_pr_payload(base, c_roots),
    )
    decisions = json.loads(out_roots["outputs"]["decisions"])
    assert decisions["studio"]["reason_code"] == "unsupported_lane_config"
    assert json.loads(out_roots["outputs"]["receipts"])["studio"] == ""
    assert json.loads(out_roots["outputs"]["receipts"])["docker"].startswith("Validated inputs ")

    # 2. `"extends": "workflow"` without explicit `global_inputs` fails closed.
    write(
        repo,
        ".github/ci-lanes.json",
        json.dumps(
            {
                "extends": "workflow",
                "lanes": {"studio": {"inputs": ["frontend/studio/**"]}, "docker": {"inputs": ["Dockerfile"]}},
            }
        ),
    )
    c_extends = commit(repo)
    out_extends = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c_extends,
        lanes_config=".github/ci-lanes.json",
        payload=_pr_payload(base, c_extends),
    )
    assert all(
        d["reason_code"] == "invalid_lanes_config"
        for d in json.loads(out_extends["outputs"]["decisions"]).values()
    )
    assert out_extends["outputs"]["receipts"] == "{}"

    # 3. Non-empty `rules` fails closed.
    write(
        repo,
        ".github/ci-lanes.json",
        json.dumps(
            {
                "global_inputs": ["package.json"],
                "rules": [{"match": "*.py", "lanes": ["studio"]}],
                "lanes": {"studio": {"inputs": ["frontend/studio/**"]}, "docker": {"inputs": ["Dockerfile"]}},
            }
        ),
    )
    c_rules = commit(repo)
    out_rules = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c_rules,
        lanes_config=".github/ci-lanes.json",
        payload=_pr_payload(base, c_rules),
    )
    assert all(
        d["reason_code"] == "invalid_lanes_config"
        for d in json.loads(out_rules["outputs"]["decisions"]).values()
    )


def test_per_lane_reuse_measurement_emits_real_per_lane_receipts_for_efficiency(tmp_path: Path) -> None:
    """Every reused lane in ci-esta/reuse/v1 carries its real lane receipt (never a synthetic hash)."""
    repo, base, c1, c2, _, _ = _init_shared_repo(tmp_path)
    out_c1 = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c1,
        lanes_config=".github/ci-lanes.json",
        payload=_pr_payload(base, c1),
    )
    receipts_c1 = json.loads(out_c1["outputs"]["receipts"])
    pr_c1_run = _pr_run(701, c1, age_hours=1)
    out_c2 = _run_action(
        workspace=repo,
        event_name="pull_request",
        sha=c2,
        lanes_config=".github/ci-lanes.json",
        payload=_pr_payload(base, c2),
        pr_runs=[pr_c1_run],
        jobs_by_run={"701": _passing_jobs(receipts_c1, completed_at=pr_c1_run["updated_at"])},
    )
    measurement = ReuseMeasurement.model_validate(out_c2["measurement"])
    assert measurement.receipt == "per-lane"
    assert len(measurement.lanes) == 1
    assert measurement.lanes[0].lane == "docker"
    assert measurement.lanes[0].receipt == receipts_c1["docker"]
