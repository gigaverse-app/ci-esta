"""End-to-end composite action tests for actions/verify-release-base."""

import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from tests.testing.git_repo import git, write

ROOT = Path(__file__).resolve().parents[2]
ACTION_DIR = ROOT / "actions/verify-release-base"
ACTION_FILE = ACTION_DIR / "action.yml"
STRICT_FAKE = ROOT / "tests/ci/github_rest_fake.cjs"

OWNER = "example-org"
REPO = "example-repo"
FULL_REPO = f"{OWNER}/{REPO}"
RELEASE_BRANCH = "release-please--branches--main"
GATE_JOB = "Validation gate"
PLAN_JOB = "Plan validation"
WORKFLOW_ID = 4201
CURRENT_RUN_ID = 9000
RELEASE_PR_NUMBER = 300
SOURCE_PR_NUMBER = 201
SOURCE_BRANCH = "feat/source-change"
BASE_TIME = datetime(2026, 12, 20, 15, 0, 0, tzinfo=UTC)
NOW_MS = int((BASE_TIME + timedelta(hours=2)).timestamp() * 1000)


def _commit_at(root: Path, message: str, timestamp: datetime) -> str:
    iso = timestamp.isoformat()
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
        "GIT_AUTHOR_DATE": iso,
        "GIT_COMMITTER_DATE": iso,
    }
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(root), "-c", "core.hooksPath=", "commit", "-q", "--allow-empty", "-m", message],
        env=env,
        check=True,
        capture_output=True,
    )
    return git(root, "rev-parse", "HEAD")


def _build_release_repo(
    root: Path,
    *,
    default_branch: str = "main",
    source_file_content: str = "v1\n",
) -> dict[str, str]:
    """Build a real Git repo with parent -> base -> release PR two-parent merge at HEAD."""
    subprocess.run(["git", "init", "-q", "-b", default_branch, str(root)], check=True)
    write(root, "app.py", "v0\n")
    parent_sha = _commit_at(root, "previous main commit", BASE_TIME)

    write(root, "app.py", source_file_content)
    base_sha = _commit_at(root, "squash merged source PR", BASE_TIME + timedelta(minutes=25))
    base_tree = git(root, "rev-parse", f"{base_sha}^{{tree}}")

    git(root, "checkout", "-q", "-b", RELEASE_BRANCH, base_sha)
    write(root, "CHANGELOG.md", "## 1.1.0\n")
    pr_head_sha = _commit_at(root, "chore(main): release 1.1.0", BASE_TIME + timedelta(minutes=35))

    git(root, "checkout", "-q", default_branch)
    merge_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "GitHub",
        "GIT_AUTHOR_EMAIL": "noreply@github.com",
        "GIT_COMMITTER_NAME": "GitHub",
        "GIT_COMMITTER_EMAIL": "noreply@github.com",
        "GIT_AUTHOR_DATE": (BASE_TIME + timedelta(minutes=36)).isoformat(),
        "GIT_COMMITTER_DATE": (BASE_TIME + timedelta(minutes=36)).isoformat(),
    }
    subprocess.run(
        ["git", "-C", str(root), "-c", "core.hooksPath=", "merge", "--no-ff", "-q", "-m", "Merge release PR", pr_head_sha],
        env=merge_env,
        check=True,
        capture_output=True,
    )
    merge_sha = git(root, "rev-parse", "HEAD")
    return {
        "parent_sha": parent_sha,
        "base_sha": base_sha,
        "base_tree": base_tree,
        "pr_head_sha": pr_head_sha,
        "merge_sha": merge_sha,
    }


def _passing_jobs(
    *,
    plan_name: str = PLAN_JOB,
    gate_name: str = GATE_JOB,
    marker: str | None = None,
    marker_conclusion: str = "success",
    completed_at: str | None = None,
    run_attempt: int = 1,
    include_plan: bool = True,
    include_gate: bool = True,
    gate_conclusion: str = "success",
    extra_jobs: list[dict] | None = None,
) -> list[dict]:
    ts = completed_at or (BASE_TIME + timedelta(minutes=22)).isoformat().replace("+00:00", "Z")
    jobs: list[dict] = []
    if include_plan:
        steps = [{"name": marker, "conclusion": marker_conclusion}] if marker is not None else []
        jobs.append(
            {
                "id": 1001,
                "name": plan_name,
                "status": "completed",
                "conclusion": "success",
                "completed_at": ts,
                "run_attempt": run_attempt,
                "steps": steps,
            }
        )
    if include_gate:
        jobs.append(
            {
                "id": 1002,
                "name": gate_name,
                "status": "completed",
                "conclusion": gate_conclusion,
                "completed_at": ts,
                "run_attempt": run_attempt,
                "steps": [],
            }
        )
    if extra_jobs:
        jobs.extend(extra_jobs)
    return jobs


def _base_context(
    repo_shas: dict[str, str],
    *,
    default_branch: str = "main",
    head_branch: str = RELEASE_BRANCH,
) -> dict:
    return {
        "eventName": "pull_request",
        "ref": f"refs/pull/{RELEASE_PR_NUMBER}/merge",
        "sha": repo_shas["merge_sha"],
        "runId": CURRENT_RUN_ID,
        "repo": {"owner": OWNER, "repo": REPO},
        "payload": {
            "repository": {"default_branch": default_branch},
            "pull_request": {
                "number": RELEASE_PR_NUMBER,
                "base": {
                    "ref": default_branch,
                    "sha": repo_shas["base_sha"],
                    "repo": {"id": 10, "full_name": FULL_REPO},
                },
                "head": {
                    "ref": head_branch,
                    "sha": repo_shas["pr_head_sha"],
                    "repo": {"id": 10, "full_name": FULL_REPO},
                },
            },
        },
    }


def _merged_pr_state(
    repo_shas: dict[str, str],
    *,
    default_branch: str = "main",
    source_pr_number: int = SOURCE_PR_NUMBER,
    source_head_sha: str = "a" * 40,
    source_branch: str = SOURCE_BRANCH,
    source_run_id: int = 7701,
) -> dict:
    created = (BASE_TIME + timedelta(minutes=18)).isoformat().replace("+00:00", "Z")
    updated = (BASE_TIME + timedelta(minutes=22)).isoformat().replace("+00:00", "Z")
    pr = {
        "number": source_pr_number,
        "merged": True,
        "merged_at": (BASE_TIME + timedelta(minutes=25)).isoformat().replace("+00:00", "Z"),
        "merge_commit_sha": repo_shas["base_sha"],
        "base": {"ref": default_branch, "sha": repo_shas["parent_sha"], "repo": {"id": 10, "full_name": FULL_REPO}},
        "head": {"ref": source_branch, "sha": source_head_sha, "repo": {"id": 10, "full_name": FULL_REPO}},
    }
    marker = f"PR evidence #{source_pr_number} head {source_head_sha}"
    return {
        "currentRun": {"id": CURRENT_RUN_ID, "workflow_id": WORKFLOW_ID},
        "runsByHead": {
            repo_shas["pr_head_sha"]: [
                {"id": CURRENT_RUN_ID, "workflow_id": WORKFLOW_ID, "head_sha": repo_shas["pr_head_sha"], "status": "in_progress", "conclusion": None}
            ],
            repo_shas["base_sha"]: [],
            source_head_sha: [
                {
                    "id": source_run_id - 1,
                    "workflow_id": WORKFLOW_ID,
                    "head_sha": source_head_sha,
                    "head_branch": source_branch,
                    "head_repository": {"full_name": FULL_REPO},
                    "event": "pull_request",
                    "status": "completed",
                    "conclusion": "cancelled",
                    "run_attempt": 1,
                    "created_at": (BASE_TIME + timedelta(minutes=10)).isoformat().replace("+00:00", "Z"),
                    "updated_at": (BASE_TIME + timedelta(minutes=12)).isoformat().replace("+00:00", "Z"),
                    "pull_requests": [],
                },
                {
                    "id": source_run_id,
                    "workflow_id": WORKFLOW_ID,
                    "head_sha": source_head_sha,
                    "head_branch": source_branch,
                    "head_repository": {"full_name": FULL_REPO},
                    "event": "pull_request",
                    "status": "completed",
                    "conclusion": "success",
                    "run_attempt": 1,
                    "created_at": created,
                    "updated_at": updated,
                    "pull_requests": [],
                },
            ],
        },
        "jobsByRun": {
            str(source_run_id): _passing_jobs(marker=marker, completed_at=updated),
        },
        "pullsByCommit": {repo_shas["base_sha"]: [{"id": source_pr_number, "number": source_pr_number}]},
        "pullsByNumber": {str(source_pr_number): pr},
        "gitCommits": {source_head_sha: {"sha": source_head_sha, "tree": {"sha": repo_shas["base_tree"]}}},
        "errors": {},
    }


def _run_action(
    cwd: Path,
    *,
    context: dict,
    api_state: dict,
    gate_job: str = GATE_JOB,
    plan_job: str = PLAN_JOB,
    base_branch: str = "",
    release_branch: str = RELEASE_BRANCH,
    max_age_hours: str = "168",
    sha: str | None = None,
    attempt: str = "1",
    recheck_parent: str = "false",
    now_ms: int = NOW_MS,
) -> dict[str, str]:
    action = yaml.safe_load(ACTION_FILE.read_text(encoding="utf-8"))
    script = action["runs"]["steps"][0]["with"]["script"]
    harness = r"""
const { strictGithub } = require(process.env.STRICT_FAKE);
const state = JSON.parse(process.env.API_STATE);
const context = JSON.parse(process.env.GHA_CONTEXT);
const fixedNow = Number(process.env.FIXED_NOW_MS);
Date.now = () => fixedNow;

function maybeFail(key) {
  const errSpec = state.errors?.[key];
  if (!errSpec) return;
  const err = new Error(errSpec.message || `simulated ${key} error`);
  if (errSpec.status) err.status = errSpec.status;
  throw err;
}

const outputs = {};
const github = strictGithub({
  actions: {
    getWorkflowRun: async ({ run_id }) => {
      maybeFail('getWorkflowRun');
      if (run_id === context.runId) return { data: state.currentRun };
      throw new Error(`unexpected getWorkflowRun(${run_id})`);
    },
    listWorkflowRuns: async ({ workflow_id, head_sha, event, branch }) => {
      maybeFail('listWorkflowRuns');
      const all = state.runsByHead?.[head_sha] || [];
      const filtered = all.filter((run) => {
        if (workflow_id && run.workflow_id && run.workflow_id !== workflow_id) return false;
        if (event && run.event && run.event !== event) return false;
        if (branch && run.head_branch && run.head_branch !== branch) return false;
        return true;
      });
      const total = state.totalCountOverride?.[head_sha] ?? filtered.length;
      return { data: { total_count: total, workflow_runs: filtered }, headers: {} };
    },
    listJobsForWorkflowRun: async ({ run_id }) => {
      maybeFail('listJobsForWorkflowRun');
      const jobs = state.jobsByRun?.[String(run_id)] || [];
      return { data: { total_count: jobs.length, jobs }, headers: {} };
    },
  },
  repos: {
    listPullRequestsAssociatedWithCommit: async ({ commit_sha }) => {
      maybeFail('listPullRequestsAssociatedWithCommit');
      return { data: state.pullsByCommit?.[commit_sha] || [], headers: {} };
    },
  },
  pulls: {
    get: async ({ pull_number }) => {
      maybeFail('pulls.get');
      const pr = state.pullsByNumber?.[String(pull_number)];
      if (!pr) throw new Error(`missing PR ${pull_number}`);
      return { data: pr };
    },
  },
  git: {
    getCommit: async ({ commit_sha }) => {
      maybeFail('git.getCommit');
      const commit = state.gitCommits?.[commit_sha];
      if (!commit) throw new Error(`missing git commit ${commit_sha}`);
      return { data: commit };
    },
  },
});

const core = {
  setOutput: (k, v) => { outputs[k] = v; },
  info: () => {},
  warning: () => {},
};
const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
new AsyncFunction('github', 'context', 'core', 'require', 'process', process.env.ACTION_SCRIPT)(
  github, context, core, require, process
).then(() => {
  console.log(JSON.stringify(outputs));
}).catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    completed = subprocess.run(
        ["node", "-e", harness],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env=os.environ
        | {
            "STRICT_FAKE": str(STRICT_FAKE),
            "ACTION_SCRIPT": script,
            "GITHUB_ACTION_PATH": str(ACTION_DIR),
            "VERIFY_RECHECK_PARENT": recheck_parent,
            "VERIFY_GATE_JOB": gate_job,
            "VERIFY_PLAN_JOB": plan_job,
            "VERIFY_BASE_BRANCH": base_branch,
            "VERIFY_RELEASE_BRANCH": release_branch,
            "VERIFY_MAX_AGE_HOURS": max_age_hours,
            "VERIFY_TESTED_SHA": sha if sha is not None else context["sha"],
            "GITHUB_RUN_ATTEMPT": attempt,
            "GHA_CONTEXT": json.dumps(context),
            "API_STATE": json.dumps(api_state),
            "FIXED_NOW_MS": str(now_ms),
        },
    )
    return json.loads(completed.stdout)


@pytest.mark.parametrize("event_kind", ["push", "schedule", "workflow_dispatch"])
def test_direct_default_branch_run_proves_exact_base(tmp_path: Path, event_kind: str) -> None:
    """INVARIANT (I4): A fresh first-attempt default-branch run passing planner and gate proves HEAD^1."""
    shas = _build_release_repo(tmp_path, default_branch="trunk")
    context = _base_context(shas, default_branch="trunk")
    completed_at = (BASE_TIME + timedelta(minutes=30)).isoformat().replace("+00:00", "Z")
    api_state = {
        "currentRun": {"id": CURRENT_RUN_ID, "workflow_id": WORKFLOW_ID},
        "runsByHead": {
            shas["pr_head_sha"]: [],
            shas["base_sha"]: [
                {
                    "id": 5100,
                    "workflow_id": WORKFLOW_ID,
                    "head_sha": shas["base_sha"],
                    "head_branch": "trunk",
                    "head_repository": {"full_name": FULL_REPO},
                    "event": event_kind,
                    "status": "completed",
                    "conclusion": "success",
                    "run_attempt": 1,
                    "created_at": (BASE_TIME + timedelta(minutes=26)).isoformat().replace("+00:00", "Z"),
                    "updated_at": completed_at,
                }
            ],
        },
        "jobsByRun": {
            "5100": _passing_jobs(
                plan_name=f"CI / {PLAN_JOB}",
                gate_name=f"CI / {GATE_JOB}",
                completed_at=completed_at,
            )
        },
        "pullsByCommit": {},
        "pullsByNumber": {},
        "gitCommits": {},
        "errors": {},
    }

    outputs = _run_action(tmp_path, context=context, api_state=api_state)
    assert outputs["proven"] == "true"
    assert outputs["proof-run-id"] == "5100"
    assert "\n" not in outputs["reason"]
    assert event_kind in outputs["reason"]


def test_unique_merged_pr_with_identical_tree_and_marker_proves_base(tmp_path: Path) -> None:
    """INVARIANT (I5/I6/I7): Unique same-repo merged PR with matching base, tree, jobs, and marker proves HEAD^1."""
    shas = _build_release_repo(tmp_path)
    context = _base_context(shas)
    api_state = _merged_pr_state(shas)

    outputs = _run_action(tmp_path, context=context, api_state=api_state)
    assert outputs["proven"] == "true"
    assert outputs["proof-run-id"] == "7701"
    assert f"#{SOURCE_PR_NUMBER}" in outputs["reason"]


def test_stale_base_squash_behind_intervening_pr_fails_while_updated_pr_passes(tmp_path: Path) -> None:
    """INVARIANT (I6/I7): A PR squash-merged behind an intervening main commit fails; an updated PR passes."""
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    write(repo, "a.txt", "0\n")
    c0 = _commit_at(repo, "initial", BASE_TIME)

    # Intervening PR #200 lands on main first.
    write(repo, "intervening.txt", "from-200\n")
    intervening = _commit_at(repo, "intervening PR #200", BASE_TIME + timedelta(minutes=10))

    # Stale PR #199 was branched from c0 (before #200) and squash-merged onto c_200.
    git(repo, "checkout", "-q", "-b", "feat/stale-199", c0)
    write(repo, "stale.txt", "from-199\n")
    head_199 = _commit_at(repo, "PR #199 head (missing intervening.txt)", BASE_TIME + timedelta(minutes=12))
    tree_199 = git(repo, "rev-parse", f"{head_199}^{{tree}}")

    git(repo, "checkout", "-q", "main")
    write(repo, "stale.txt", "from-199\n")
    squash_199 = _commit_at(repo, "squash PR #199 behind #200", BASE_TIME + timedelta(minutes=20))
    assert git(repo, "rev-parse", f"{squash_199}^{{tree}}") != tree_199

    # Release PR on top of squash_199 -> MUST fail closed.
    git(repo, "checkout", "-q", "-b", RELEASE_BRANCH, squash_199)
    write(repo, "CHANGELOG.md", "## 1.0.1\n")
    rel_head_stale = _commit_at(repo, "release 1.0.1", BASE_TIME + timedelta(minutes=25))
    git(repo, "checkout", "-q", "main")
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@e", "-c", "core.hooksPath=", "merge", "--no-ff", "-q", rel_head_stale],
        check=True,
        capture_output=True,
    )
    rel_merge_stale = git(repo, "rev-parse", "HEAD")

    stale_shas = {
        "parent_sha": c0,  # what PR #199 targeted (behind c_200!)
        "base_sha": squash_199,
        "base_tree": tree_199,
        "pr_head_sha": rel_head_stale,
        "merge_sha": rel_merge_stale,
    }
    stale_out = _run_action(
        repo,
        context=_base_context(stale_shas),
        api_state=_merged_pr_state(stale_shas, source_pr_number=199, source_head_sha=head_199, source_branch="feat/stale-199"),
    )
    assert stale_out["proven"] == "false"
    assert stale_out["proof-run-id"] == ""

    # The stale squash remains unproven even if its real parent is independently proven.
    assert stale_out["recheck-base"] == ""
    source = _merged_pr_state(stale_shas, source_pr_number=199, source_head_sha=head_199, source_branch="feat/stale-199")
    parent = _merged_pr_state(
        {**stale_shas, "base_sha": intervening, "base_tree": git(repo, "rev-parse", f"{intervening}^{{tree}}")},
        source_pr_number=200,
        source_run_id=7702,
    )
    for key in ("runsByHead", "jobsByRun", "pullsByCommit", "pullsByNumber", "gitCommits"):
        source[key].update(parent[key])

    def recheck() -> dict[str, str]:
        result = _run_action(repo, context=_base_context(stale_shas), api_state=source, recheck_parent="true")
        assert result["proven"] == "false"
        assert result["proof-run-id"] == ""
        return result

    assert _run_action(repo, context=_base_context(stale_shas), api_state=source)["recheck-base"] == ""
    verified = recheck()
    assert verified["recheck-base"] == intervening
    assert "7702" in verified["reason"]
    # A merge resolution that changed the reviewed tree cannot supply a range
    # to a workflow whose workers check out the PR head.
    other_tree = git(repo, "rev-parse", f"{squash_199}^{{tree}}")
    other_merge = git(repo, "commit-tree", other_tree, "-p", squash_199, "-p", rel_head_stale, "-m", "resolution")
    git(repo, "checkout", "-q", "--detach", other_merge)
    divergent = _run_action(
        repo, context=_base_context({**stale_shas, "merge_sha": other_merge}), api_state=source, recheck_parent="true"
    )
    assert divergent["proven"] == "false" and divergent["recheck-base"] == ""
    assert "match the merge tree" in divergent["reason"]
    git(repo, "checkout", "-q", "main")

    source["errors"]["git.getCommit"] = {"status": 429}
    assert recheck()["recheck-base"] == ""
    source["errors"].clear()
    marker = source["jobsByRun"]["7702"][0]["steps"].pop()
    assert recheck()["recheck-base"] == ""
    source["jobsByRun"]["7702"][0]["steps"].append(marker)
    source["runsByHead"][head_199][1]["conclusion"] = "failure"
    assert recheck()["recheck-base"] == ""
    source["runsByHead"][head_199][1]["conclusion"] = "success"
    active = source["runsByHead"][head_199][1]
    active["run_attempt"] = 2
    assert recheck()["recheck-base"] == ""
    active["run_attempt"] = 1
    source["pullsByNumber"]["200"]["base"]["sha"] = "f" * 40
    assert recheck()["recheck-base"] == ""  # two stale squashes with no proven ancestor behind them

    # Fresh PR #201 is based on squash_199, so its checked head tree equals its squash tree.
    git(repo, "checkout", "-q", "main")
    git(repo, "reset", "--hard", "-q", squash_199)
    git(repo, "checkout", "-q", "-b", "feat/fresh-201", squash_199)
    write(repo, "fresh.txt", "from-201\n")
    head_201 = _commit_at(repo, "PR #201 head", BASE_TIME + timedelta(minutes=26))
    tree_201 = git(repo, "rev-parse", f"{head_201}^{{tree}}")

    git(repo, "checkout", "-q", "main")
    write(repo, "fresh.txt", "from-201\n")
    squash_201 = _commit_at(repo, "squash PR #201", BASE_TIME + timedelta(minutes=30))
    assert git(repo, "rev-parse", f"{squash_201}^{{tree}}") == tree_201

    git(repo, "checkout", "-q", "-B", RELEASE_BRANCH, squash_201)
    write(repo, "CHANGELOG.md", "## 1.0.2\n")
    rel_head_fresh = _commit_at(repo, "release 1.0.2", BASE_TIME + timedelta(minutes=35))
    git(repo, "checkout", "-q", "main")
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=T", "-c", "user.email=t@e", "-c", "core.hooksPath=", "merge", "--no-ff", "-q", rel_head_fresh],
        check=True,
        capture_output=True,
    )
    rel_merge_fresh = git(repo, "rev-parse", "HEAD")

    fresh_shas = {
        "parent_sha": squash_199,
        "base_sha": squash_201,
        "base_tree": tree_201,
        "pr_head_sha": rel_head_fresh,
        "merge_sha": rel_merge_fresh,
    }
    fresh_state = _merged_pr_state(fresh_shas, source_pr_number=201, source_head_sha=head_201, source_branch="feat/fresh-201")
    fresh_state["runsByHead"][head_201][1]["created_at"] = (BASE_TIME + timedelta(minutes=27)).isoformat().replace("+00:00", "Z")
    fresh_state["runsByHead"][head_201][1]["updated_at"] = (BASE_TIME + timedelta(minutes=29)).isoformat().replace("+00:00", "Z")
    fresh_out = _run_action(repo, context=_base_context(fresh_shas), api_state=fresh_state)
    assert fresh_out["proven"] == "true"
    assert fresh_out["proof-run-id"] == "7701"


def _build_stale_chain(repo: Path, stale_count: int) -> tuple[dict[str, str], list[str], dict]:
    """main = proven commit, then ``stale_count`` squashes whose PRs all passed against an older tip."""
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    write(repo, "a.txt", "0\n")
    commits = [_commit_at(repo, "root", BASE_TIME)]
    for index in range(stale_count + 1):
        write(repo, f"change_{index}.txt", "x\n")
        commits.append(_commit_at(repo, f"squash {index}", BASE_TIME + timedelta(minutes=2 + index)))
    git(repo, "checkout", "-q", "-b", RELEASE_BRANCH)
    write(repo, "CHANGELOG.md", "## 1.0.1\n")
    head = _commit_at(repo, "release", BASE_TIME + timedelta(minutes=40))
    git(repo, "checkout", "-q", "main")
    merge = git(repo, "commit-tree", f"{head}^{{tree}}", "-p", commits[-1], "-p", head, "-m", "merge")
    git(repo, "checkout", "-q", "--detach", merge)

    release = {"base_sha": commits[-1], "pr_head_sha": head, "merge_sha": merge}
    state: dict = {}
    for index, sha in enumerate(commits[1:]):
        source = _merged_pr_state(
            {
                **release,
                "base_sha": sha,
                "base_tree": git(repo, "rev-parse", f"{sha}^{{tree}}"),
                # Only the first commit's PR was tested on its real parent.
                "parent_sha": commits[0],
            },
            source_pr_number=500 + index,
            source_head_sha=f"{index + 1:040x}",
            source_run_id=8000 + 10 * index,
        )
        for key, value in source.items():
            state.setdefault(key, {}).update(value)
    return release, commits, state


def _recheck_chain(repo: Path, release: dict[str, str], state: dict) -> dict[str, str]:
    result = _run_action(repo, context=_base_context(release), api_state=state, recheck_parent="true")
    # ENFORCEMENT: an ancestor's success is a comparison base and never proof for the release base.
    assert (result["proven"], result["proof-run-id"]) == ("false", "")
    return result


@pytest.mark.parametrize(("stale_count", "recovered"), [(1, True), (2, True), (5, True), (6, False)])
def test_recheck_walks_stale_squashes_to_the_nearest_proven_ancestor_within_the_bound(
    tmp_path: Path, stale_count: int, recovered: bool
) -> None:
    """INVARIANT: recheck-base is the nearest proven first-parent ancestor, at most five commits behind."""
    release, commits, state = _build_stale_chain(tmp_path, stale_count)
    result = _recheck_chain(tmp_path, release, state)
    assert result["recheck-base"] == (commits[1] if recovered else "")
    if recovered:
        assert "run 8000" in result["reason"]
        # Every skipped squash is named, so the summary explains the whole range.
        assert all(f"#{500 + index} base" in result["reason"] for index in range(1, stale_count + 1))


@pytest.mark.parametrize(
    "doubt", ["failed", "rerun", "cancelled", "unowned", "forked", "no_pull_request", "tree", "main_failure", "api_error"]
)
@pytest.mark.parametrize("position", ["intermediate", "ancestor"])
def test_recheck_never_walks_past_a_commit_with_doubtful_evidence(tmp_path: Path, doubt: str, position: str) -> None:
    """INVARIANT: only a cleanly passing stale squash may be skipped; any other doubt ends the walk."""
    release, commits, state = _build_stale_chain(tmp_path, 3)
    index = {"intermediate": 2, "ancestor": 0}[position]
    sha, head, run_id = commits[index + 1], f"{index + 1:040x}", 8000 + 10 * index
    run = state["runsByHead"][head][1]
    pull = state["pullsByNumber"][str(500 + index)]
    if doubt == "failed":
        run["conclusion"] = "failure"
    elif doubt == "rerun":
        run["run_attempt"] = 2
    elif doubt == "cancelled":
        run["conclusion"] = "cancelled"
    elif doubt == "unowned":
        state["jobsByRun"][str(run_id)][0]["steps"] = []
    elif doubt == "forked":
        pull["head"]["repo"] = {"id": 99, "full_name": "fork/project"}
    elif doubt == "no_pull_request":
        state["pullsByCommit"][sha] = []
    elif doubt == "tree":
        # Tested on the real parent, yet the landed tree is not the tested one.
        pull["base"]["sha"] = commits[index]
        state["gitCommits"][head]["tree"]["sha"] = "d" * 40
    elif doubt == "main_failure":
        state["runsByHead"][sha] = [{**run, "id": 9900, "head_sha": sha, "head_branch": "main", "event": "push", "conclusion": "failure"}]
    else:
        state["errors"]["listPullRequestsAssociatedWithCommit"] = {"status": 429}
    assert _recheck_chain(tmp_path, release, state)["recheck-base"] == ""


def _make_release_squash(state: dict, commits: list[str], index: int, *, waived: bool = True, stale: bool = False) -> None:
    """Turn chain commit ``index`` into a merged release PR; a waived run skipped its planner and test lanes."""
    pull = state["pullsByNumber"][str(500 + index)]
    pull["head"]["ref"] = RELEASE_BRANCH
    if not stale:
        pull["base"]["sha"] = commits[index]
    state["runsByHead"][f"{index + 1:040x}"][1]["head_branch"] = RELEASE_BRANCH
    if waived:
        plan = state["jobsByRun"][str(8000 + 10 * index)][0]
        plan.update(conclusion="skipped", steps=[])


@pytest.mark.parametrize("run", ["waived", "full", "stale"])
@pytest.mark.parametrize("position", [1, 2, 3])
def test_recheck_continues_past_a_merged_release_pr(tmp_path: Path, position: int, run: str) -> None:
    """INVARIANT: a cleanly landed release PR is stepped over, and its own changes stay in the rechecked range."""
    release, commits, state = _build_stale_chain(tmp_path, 3)
    _make_release_squash(state, commits, position, waived=run != "full", stale=run == "stale")
    result = _recheck_chain(tmp_path, release, state)
    assert result["recheck-base"] == commits[1]
    assert "run 8000" in result["reason"]
    assert f"#{500 + position}" in result["reason"]
    # Without the opt-in a release PR still ends the lookup.
    assert _run_action(tmp_path, context=_base_context(release), api_state=state)["recheck-base"] == ""


@pytest.mark.parametrize(
    ("ref", "sha", "recovered"),
    [(RELEASE_BRANCH, "e" * 40, True), (RELEASE_BRANCH, f"{3:040x}", False), (SOURCE_BRANCH, "e" * 40, False)],
)
def test_recheck_accepts_a_release_run_listed_under_the_next_release_pr(tmp_path: Path, ref: str, sha: str, recovered: bool) -> None:
    """
    INVARIANT: reusing the release branch does not hide the merged release PR's own run.

    GitHub lists the PR that is open on a run's branch now, not the one it ran for. Release Please reuses
    one branch, so during every refresh the previous release's run names the current release PR.
    """
    release, commits, state = _build_stale_chain(tmp_path, 3)
    _make_release_squash(state, commits, 2)
    state["runsByHead"][f"{3:040x}"][1]["pull_requests"] = [{"number": 999, "head": {"ref": ref, "sha": sha}}]
    assert _recheck_chain(tmp_path, release, state)["recheck-base"] == (commits[1] if recovered else "")


@pytest.mark.parametrize("waived", [True, False])
def test_a_merged_release_pr_is_never_the_recheck_base(tmp_path: Path, waived: bool) -> None:
    """INVARIANT: a release PR's own run proves nothing, even when it ran every lane on the exact parent."""
    release, commits, state = _build_stale_chain(tmp_path, 1)
    _make_release_squash(state, commits, 0, waived=waived)
    assert _recheck_chain(tmp_path, release, state)["recheck-base"] == ""


@pytest.mark.parametrize(("stale_count", "recovered"), [(5, True), (6, False)])
def test_a_merged_release_pr_counts_against_the_recheck_bound(tmp_path: Path, stale_count: int, recovered: bool) -> None:
    release, commits, state = _build_stale_chain(tmp_path, stale_count)
    _make_release_squash(state, commits, 3)
    assert _recheck_chain(tmp_path, release, state)["recheck-base"] == (commits[1] if recovered else "")


@pytest.mark.parametrize("planner_ran", [True, False])
def test_a_default_branch_run_on_a_release_commit_needs_its_planner(tmp_path: Path, planner_ran: bool) -> None:
    """INVARIANT: only a direct run that planned validation makes a release commit a recheck base."""
    release, commits, state = _build_stale_chain(tmp_path, 3)
    _make_release_squash(state, commits, 2)
    source = state["runsByHead"][f"{3:040x}"][1]
    state["runsByHead"][commits[3]] = [{**source, "id": 9900, "head_sha": commits[3], "head_branch": "main", "event": "schedule"}]
    jobs = _passing_jobs()
    if not planner_ran:
        jobs[0]["conclusion"] = "skipped"
    state["jobsByRun"]["9900"] = jobs
    assert _recheck_chain(tmp_path, release, state)["recheck-base"] == (commits[3] if planner_ran else commits[1])


@pytest.mark.parametrize(
    "doubt",
    [
        "failed", "rerun", "cancelled", "unowned", "forked", "fork_run", "other_pr_run", "no_pull_request", "ambiguous",
        "tree", "main_failure", "expired", "gate_failed", "gate_missing", "gate_skipped", "plan_failed", "plan_cancelled",
        "plan_missing", "plan_duplicated", "other_workflow_plan", "ordinary_pr_waived",
    ],
)  # fmt: skip
def test_recheck_stops_at_a_release_pr_with_doubtful_evidence(tmp_path: Path, doubt: str) -> None:
    """INVARIANT: only the release waiver itself is excused; every other doubt keeps the full suite."""
    release, commits, state = _build_stale_chain(tmp_path, 3)
    index, sha, head, run_id = 2, commits[3], f"{3:040x}", "8020"
    _make_release_squash(state, commits, index, waived=doubt != "unowned")
    run = state["runsByHead"][head][1]
    pull = state["pullsByNumber"]["502"]
    jobs = state["jobsByRun"][run_id]
    plan, gate = jobs
    if doubt == "failed":
        run["conclusion"] = "failure"
    elif doubt == "rerun":
        run["run_attempt"] = 2
    elif doubt == "cancelled":
        run["conclusion"] = "cancelled"
    elif doubt == "unowned":
        plan["steps"] = []
    elif doubt == "forked":
        pull["head"]["repo"] = {"id": 99, "full_name": "fork/project"}
    elif doubt == "fork_run":
        run["head_repository"] = {"full_name": "fork/project"}
    elif doubt == "other_pr_run":
        run["pull_requests"] = [{"number": 999}]
    elif doubt == "no_pull_request":
        state["pullsByCommit"][sha] = []
    elif doubt == "ambiguous":
        state["pullsByCommit"][sha].append({"id": 599, "number": 599})
        state["pullsByNumber"]["599"] = {**pull, "number": 599}
    elif doubt == "tree":
        state["gitCommits"][head]["tree"]["sha"] = "d" * 40
    elif doubt == "main_failure":
        state["runsByHead"][sha] = [{**run, "id": 9900, "head_sha": sha, "head_branch": "main", "event": "push", "conclusion": "failure"}]
    elif doubt == "expired":
        gate["completed_at"] = "2026-12-01T00:00:00Z"
    elif doubt.startswith("gate_"):
        if doubt == "gate_missing":
            jobs.remove(gate)
        else:
            gate["conclusion"] = {"gate_failed": "failure", "gate_skipped": "skipped"}[doubt]
    elif doubt == "plan_failed":
        plan["conclusion"] = "failure"
    elif doubt == "plan_cancelled":
        plan["conclusion"] = "cancelled"
    elif doubt == "plan_missing":
        jobs.remove(plan)
    elif doubt == "plan_duplicated":
        jobs.append({**plan, "id": 1003})
    elif doubt == "other_workflow_plan":
        plan["name"] = f"Other / {PLAN_JOB}"
    else:
        pull["head"]["ref"] = run["head_branch"] = SOURCE_BRANCH
    assert _recheck_chain(tmp_path, release, state)["recheck-base"] == ""


@pytest.mark.parametrize(("depth", "recovered"), [("5", False), ("6", True)])
def test_recheck_needs_history_through_the_ancestors_parent(tmp_path: Path, depth: str, recovered: bool) -> None:
    """INVARIANT: checkout depth (commits behind + 3) bounds the walk; missing history fails closed."""
    origin = tmp_path / "origin"
    release, commits, state = _build_stale_chain(origin, 3)
    git(origin, "branch", "release-merge", release["merge_sha"])
    clone = tmp_path / "clone"
    subprocess.run(
        ["git", "clone", "-q", "--depth", depth, "--branch", "release-merge", f"file://{origin.as_posix()}", str(clone)],
        check=True,
    )
    assert _recheck_chain(clone, release, state)["recheck-base"] == (commits[1] if recovered else "")


@pytest.mark.parametrize(
    ("depth", "mode", "expected"),
    [
        ("1", "direct", "false"),
        ("2", "direct", "true"),
        ("2", "merged", "false"),
        ("3", "merged", "true"),
    ],
)
def test_shallow_checkout_depth_contract(tmp_path: Path, depth: str, mode: str, expected: str) -> None:
    """INVARIANT (I2/I6): Direct base proof requires fetch-depth >= 2; merged PR proof requires fetch-depth >= 3."""
    origin = tmp_path / "origin"
    shas = _build_release_repo(origin)
    clone = tmp_path / f"clone-{depth}-{mode}"
    subprocess.run(["git", "clone", "-q", "--depth", depth, f"file://{origin.as_posix()}", str(clone)], check=True)
    context = _base_context(shas)
    if mode == "direct":
        completed_at = (BASE_TIME + timedelta(minutes=30)).isoformat().replace("+00:00", "Z")
        api_state = {
            "currentRun": {"id": CURRENT_RUN_ID, "workflow_id": WORKFLOW_ID},
            "runsByHead": {
                shas["pr_head_sha"]: [],
                shas["base_sha"]: [
                    {
                        "id": 5200,
                        "head_repository": {"full_name": FULL_REPO},
                        "workflow_id": WORKFLOW_ID,
                        "head_sha": shas["base_sha"],
                        "head_branch": "main",
                        "event": "schedule",
                        "status": "completed",
                        "conclusion": "success",
                        "run_attempt": 1,
                        "created_at": completed_at,
                        "updated_at": completed_at,
                    }
                ],
            },
            "jobsByRun": {"5200": _passing_jobs(completed_at=completed_at)},
            "pullsByCommit": {},
            "pullsByNumber": {},
            "gitCommits": {},
            "errors": {},
        }
    else:
        api_state = _merged_pr_state(shas)
    outputs = _run_action(clone, context=context, api_state=api_state)
    assert outputs["proven"] == expected


@pytest.mark.parametrize(
    "scenario",
    [
        "non-pr-event",
        "rerun-attempt",
        "fork-release-pr",
        "fork-release-repo-id",
        "wrong-workflow-ref",
        "wrong-release-branch",
        "wrong-base-branch",
        "invalid-max-age-zero",
        "invalid-max-age-high",
        "wildcard-gate-job",
        "checked-out-not-merge",
        "prior-head-failure",
        "prior-head-timed-out",
        "direct-failure-blocks-pr-fallthrough",
        "direct-noop-success-cannot-mask-older-direct-failure",
        "direct-rerun-blocks-pr-fallthrough",
        "direct-expired-blocks-proof",
        "direct-wrong-branch-ignored-no-pr",
        "direct-pr-event-ignored-no-pr",
        "no-merged-pr",
        "ambiguous-merged-prs",
        "unmerged-pr",
        "fork-source-pr",
        "fork-source-repo-id",
        "chained-release-pr-explicit",
        "chained-release-pr-implicit",
        "stale-source-base",
        "tree-divergence",
        "source-run-rerun",
        "source-run-failed",
        "source-run-fork-head-repo",
        "source-run-unknown-owner",
        "source-run-same-job",
        "source-run-nested-gate",
        "source-run-missing-time",
        "source-run-other-pr-association",
        "source-run-before-parent",
        "source-run-expired",
        "source-run-future-completion",
        "missing-marker",
        "wrong-marker-pr",
        "failed-marker",
        "missing-plan-job",
        "missing-gate-job",
        "skipped-gate-job",
        "duplicate-plan-job",
        "attempt-race-on-jobs",
        "api-error-runs",
        "api-rate-limited",
        "api-1000-limit",
        "api-error-git-commit",
    ],
)
def test_fails_closed_on_every_unsafe_or_uncertain_condition(tmp_path: Path, scenario: str) -> None:
    """INVARIANT (I1-I7): Every ambiguity, divergence, missing marker, fork, rerun, staleness, or API error emits proven='false'."""
    shas = _build_release_repo(tmp_path)
    context = _base_context(shas)
    api_state = _merged_pr_state(shas)
    source_head_sha = "a" * 40
    source_run = api_state["runsByHead"][source_head_sha][1]
    source_pr = api_state["pullsByNumber"][str(SOURCE_PR_NUMBER)]

    gate_job = GATE_JOB
    plan_job = PLAN_JOB
    base_branch = ""
    release_branch = RELEASE_BRANCH
    max_age_hours = "168"
    attempt = "1"
    now_ms = NOW_MS

    if scenario == "non-pr-event":
        context["eventName"] = "push"
    elif scenario == "rerun-attempt":
        attempt = "2"
    elif scenario == "fork-release-pr":
        context["payload"]["pull_request"]["head"]["repo"]["full_name"] = "fork-org/example-repo"
    elif scenario == "fork-release-repo-id":
        context["payload"]["pull_request"]["head"]["repo"]["id"] = 999
    elif scenario == "wrong-workflow-ref":
        context["ref"] = f"refs/heads/{RELEASE_BRANCH}"
    elif scenario == "wrong-release-branch":
        release_branch = "release-please--branches--other"
    elif scenario == "wrong-base-branch":
        base_branch = "develop"
    elif scenario == "invalid-max-age-zero":
        max_age_hours = "0"
    elif scenario == "invalid-max-age-high":
        max_age_hours = "169"
    elif scenario == "wildcard-gate-job":
        gate_job = "Validation*"
    elif scenario == "checked-out-not-merge":
        git(tmp_path, "checkout", "-q", shas["pr_head_sha"])
    elif scenario == "prior-head-failure":
        api_state["runsByHead"][shas["pr_head_sha"]].append(
            {
                "id": 8999,
                "workflow_id": WORKFLOW_ID,
                "head_sha": shas["pr_head_sha"],
                "event": "pull_request",
                "status": "completed",
                "conclusion": "failure",
                "run_attempt": 1,
            }
        )
    elif scenario == "prior-head-timed-out":
        api_state["runsByHead"][shas["pr_head_sha"]].append(
            {
                "id": 8998,
                "workflow_id": WORKFLOW_ID,
                "head_sha": shas["pr_head_sha"],
                "event": "pull_request",
                "status": "completed",
                "conclusion": "timed_out",
                "run_attempt": 1,
            }
        )
    elif scenario == "direct-failure-blocks-pr-fallthrough":
        api_state["runsByHead"][shas["base_sha"]] = [
            {
                "id": 5300,
                "workflow_id": WORKFLOW_ID,
                "head_sha": shas["base_sha"],
                "head_branch": "main",
                "event": "schedule",
                "status": "completed",
                "conclusion": "failure",
                "run_attempt": 1,
                "created_at": (BASE_TIME + timedelta(minutes=40)).isoformat().replace("+00:00", "Z"),
                "updated_at": (BASE_TIME + timedelta(minutes=45)).isoformat().replace("+00:00", "Z"),
            }
        ]
    elif scenario == "direct-noop-success-cannot-mask-older-direct-failure":
        api_state["runsByHead"][shas["base_sha"]] = [
            {
                "id": 5300,
                "workflow_id": WORKFLOW_ID,
                "head_sha": shas["base_sha"],
                "head_branch": "main",
                "event": "schedule",
                "status": "completed",
                "conclusion": "failure",
                "run_attempt": 1,
                "created_at": (BASE_TIME + timedelta(minutes=40)).isoformat().replace("+00:00", "Z"),
                "updated_at": (BASE_TIME + timedelta(minutes=45)).isoformat().replace("+00:00", "Z"),
            },
            {
                "id": 5310,
                "workflow_id": WORKFLOW_ID,
                "head_sha": shas["base_sha"],
                "head_branch": "main",
                "event": "workflow_dispatch",
                "status": "completed",
                "conclusion": "success",
                "run_attempt": 1,
                "created_at": (BASE_TIME + timedelta(minutes=50)).isoformat().replace("+00:00", "Z"),
                "updated_at": (BASE_TIME + timedelta(minutes=51)).isoformat().replace("+00:00", "Z"),
            },
        ]
        api_state["jobsByRun"]["5310"] = []
    elif scenario == "direct-rerun-blocks-pr-fallthrough":
        api_state["runsByHead"][shas["base_sha"]] = [
            {
                "id": 5301,
                "workflow_id": WORKFLOW_ID,
                "head_sha": shas["base_sha"],
                "head_branch": "main",
                "event": "schedule",
                "status": "completed",
                "conclusion": "success",
                "run_attempt": 2,
                "created_at": (BASE_TIME + timedelta(minutes=40)).isoformat().replace("+00:00", "Z"),
                "updated_at": (BASE_TIME + timedelta(minutes=45)).isoformat().replace("+00:00", "Z"),
            }
        ]
    elif scenario == "direct-expired-blocks-proof":
        old_ts = (BASE_TIME - timedelta(days=10)).isoformat().replace("+00:00", "Z")
        api_state["runsByHead"][shas["base_sha"]] = [
            {
                "id": 5302,
                "workflow_id": WORKFLOW_ID,
                "head_sha": shas["base_sha"],
                "head_branch": "main",
                "event": "schedule",
                "status": "completed",
                "conclusion": "success",
                "run_attempt": 1,
                "created_at": old_ts,
                "updated_at": old_ts,
            }
        ]
        api_state["jobsByRun"]["5302"] = _passing_jobs(completed_at=old_ts)
    elif scenario == "direct-wrong-branch-ignored-no-pr":
        api_state["runsByHead"][shas["base_sha"]] = [
            {
                "id": 5303,
                "workflow_id": WORKFLOW_ID,
                "head_sha": shas["base_sha"],
                "head_branch": "feat/other",
                "event": "workflow_dispatch",
                "status": "completed",
                "conclusion": "success",
                "run_attempt": 1,
                "created_at": (BASE_TIME + timedelta(minutes=30)).isoformat().replace("+00:00", "Z"),
                "updated_at": (BASE_TIME + timedelta(minutes=31)).isoformat().replace("+00:00", "Z"),
            }
        ]
        api_state["pullsByCommit"][shas["base_sha"]] = []
    elif scenario == "direct-pr-event-ignored-no-pr":
        api_state["runsByHead"][shas["base_sha"]] = [
            {
                "id": 5304,
                "workflow_id": WORKFLOW_ID,
                "head_sha": shas["base_sha"],
                "head_branch": "main",
                "event": "pull_request",
                "status": "completed",
                "conclusion": "success",
                "run_attempt": 1,
                "created_at": (BASE_TIME + timedelta(minutes=30)).isoformat().replace("+00:00", "Z"),
                "updated_at": (BASE_TIME + timedelta(minutes=31)).isoformat().replace("+00:00", "Z"),
            }
        ]
        api_state["pullsByCommit"][shas["base_sha"]] = []
    elif scenario == "no-merged-pr":
        api_state["pullsByCommit"][shas["base_sha"]] = []
    elif scenario == "ambiguous-merged-prs":
        api_state["pullsByCommit"][shas["base_sha"]].append({"id": 202, "number": 202})
        api_state["pullsByNumber"]["202"] = {**source_pr, "number": 202}
    elif scenario == "unmerged-pr":
        source_pr["merged"] = False
    elif scenario == "fork-source-pr":
        source_pr["head"]["repo"]["full_name"] = "fork-org/example-repo"
    elif scenario == "fork-source-repo-id":
        source_pr["head"]["repo"]["id"] = 999
    elif scenario == "chained-release-pr-explicit":
        source_pr["head"]["ref"] = RELEASE_BRANCH
        source_run["head_branch"] = RELEASE_BRANCH
    elif scenario == "chained-release-pr-implicit":
        release_branch = ""
        source_pr["head"]["ref"] = RELEASE_BRANCH
        source_run["head_branch"] = RELEASE_BRANCH
    elif scenario == "stale-source-base":
        source_pr["base"]["sha"] = "b" * 40
    elif scenario == "tree-divergence":
        api_state["gitCommits"][source_head_sha]["tree"]["sha"] = "f" * 40
    elif scenario == "source-run-rerun":
        source_run["run_attempt"] = 2
    elif scenario == "source-run-failed":
        source_run["conclusion"] = "failure"
    elif scenario == "source-run-unknown-owner":
        source_run.pop("head_repository")
    elif scenario == "source-run-same-job":
        gate_job = plan_job
    elif scenario == "source-run-nested-gate":
        api_state["jobsByRun"]["7701"][1]["name"] = "Other / " + gate_job
    elif scenario == "source-run-missing-time":
        api_state["jobsByRun"]["7701"][1].pop("completed_at")
    elif scenario == "source-run-fork-head-repo":
        source_run["head_repository"] = {"full_name": "fork-org/example-repo"}
    elif scenario == "source-run-other-pr-association":
        source_run["pull_requests"] = [{"number": 999}]
    elif scenario == "source-run-before-parent":
        source_run["created_at"] = (BASE_TIME - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    elif scenario == "source-run-expired":
        now_ms = int((BASE_TIME + timedelta(hours=200)).timestamp() * 1000)
    elif scenario == "source-run-future-completion":
        future_ts = (BASE_TIME + timedelta(hours=5)).isoformat().replace("+00:00", "Z")
        api_state["jobsByRun"]["7701"] = _passing_jobs(
            marker=f"PR evidence #{SOURCE_PR_NUMBER} head {source_head_sha}",
            completed_at=future_ts,
        )
    elif scenario == "missing-marker":
        api_state["jobsByRun"]["7701"] = _passing_jobs(marker=None)
    elif scenario == "wrong-marker-pr":
        api_state["jobsByRun"]["7701"] = _passing_jobs(marker=f"PR evidence #999 head {source_head_sha}")
    elif scenario == "failed-marker":
        api_state["jobsByRun"]["7701"] = _passing_jobs(
            marker=f"PR evidence #{SOURCE_PR_NUMBER} head {source_head_sha}",
            marker_conclusion="failure",
        )
    elif scenario == "missing-plan-job":
        api_state["jobsByRun"]["7701"] = _passing_jobs(include_plan=False)
    elif scenario == "missing-gate-job":
        api_state["jobsByRun"]["7701"] = _passing_jobs(include_gate=False)
    elif scenario == "skipped-gate-job":
        api_state["jobsByRun"]["7701"] = _passing_jobs(
            marker=f"PR evidence #{SOURCE_PR_NUMBER} head {source_head_sha}",
            gate_conclusion="skipped",
        )
    elif scenario == "duplicate-plan-job":
        marker = f"PR evidence #{SOURCE_PR_NUMBER} head {source_head_sha}"
        api_state["jobsByRun"]["7701"] = _passing_jobs(
            marker=marker,
            extra_jobs=[
                {
                    "id": 1003,
                    "name": PLAN_JOB,
                    "status": "completed",
                    "conclusion": "success",
                    "completed_at": (BASE_TIME + timedelta(minutes=22)).isoformat().replace("+00:00", "Z"),
                    "run_attempt": 1,
                    "steps": [{"name": marker, "conclusion": "success"}],
                }
            ],
        )
    elif scenario == "attempt-race-on-jobs":
        api_state["jobsByRun"]["7701"] = _passing_jobs(
            marker=f"PR evidence #{SOURCE_PR_NUMBER} head {source_head_sha}",
            run_attempt=2,
        )
    elif scenario == "api-error-runs":
        api_state["errors"]["listWorkflowRuns"] = {"message": "server error", "status": 500}
    elif scenario == "api-rate-limited":
        api_state["errors"]["listWorkflowRuns"] = {"message": "rate limit exceeded", "status": 429}
    elif scenario == "api-1000-limit":
        api_state["totalCountOverride"] = {source_head_sha: 1001}
    elif scenario == "api-error-git-commit":
        api_state["errors"]["git.getCommit"] = {"message": "not found", "status": 404}

    outputs = _run_action(
        tmp_path,
        context=context,
        api_state=api_state,
        gate_job=gate_job,
        plan_job=plan_job,
        base_branch=base_branch,
        release_branch=release_branch,
        max_age_hours=max_age_hours,
        attempt=attempt,
        now_ms=now_ms,
    )
    assert outputs["proven"] == "false", (scenario, outputs)
    assert outputs["proof-run-id"] == "", (scenario, outputs)
    assert outputs["reason"] and "\n" not in outputs["reason"], (scenario, outputs)
