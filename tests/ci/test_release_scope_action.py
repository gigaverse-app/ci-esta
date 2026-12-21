"""End-to-end composite action tests for actions/release-scope."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.testing.git_repo import commit, git, merge_pr, write

ROOT = Path(__file__).resolve().parents[2]
ACTION_DIR = ROOT / "actions/release-scope"
ACTION_FILE = ACTION_DIR / "action.yml"
STRICT_FAKE = ROOT / "tests/ci/github_rest_fake.cjs"
RELEASE_BRANCH = "release-please--branches--main"
OWNER = "example-org"
REPO = "example-repo"
FULL_REPO = f"{OWNER}/{REPO}"
PR_NUMBER = 361


def _make_python_release_repo(
    root: Path, *, default_branch: str = "main", extra_change: bool = False
) -> tuple[str, str, str]:
    subprocess.run(["git", "init", "-q", "-b", default_branch, str(root)], check=True)
    project = '[project]\nname = "example-pkg"\nversion = "1.44.1"\n'
    lock = 'version = 1\n[[package]]\nname = "example-pkg"\nversion = "1.44.1"\nsource = { editable = "." }\n'
    write(root, "pyproject.toml", project)
    write(root, "uv.lock", lock)
    write(root, ".release-please-manifest.json", '{".": "1.44.1"}\n')
    write(root, "CHANGELOG.md", "# Changelog\n")
    base = commit(root, "base")

    def mutate() -> None:
        write(root, "pyproject.toml", project.replace("1.44.1", "1.45.0"))
        write(root, "uv.lock", lock.replace("1.44.1", "1.45.0"))
        write(root, ".release-please-manifest.json", '{".": "1.45.0"}\n')
        write(root, "CHANGELOG.md", "# Changelog\n## 1.45.0\n")
        if extra_change:
            write(root, "src/feature.py", "changed = True\n")

    pr_head, merge_sha = merge_pr(
        root,
        base=base,
        mutate=mutate,
        base_branch=default_branch,
        head_branch=RELEASE_BRANCH,
        message="chore(main): release 1.45.0",
    )
    return base, pr_head, merge_sha


def _make_services_release_repo(root: Path, *, extra_change: bool = False) -> tuple[str, str, str]:
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    base_manifest = {
        ".releases/alpha_service": "1.0.0",
        ".releases/beta_worker": "0.1.0",
    }
    write(root, ".release-please-manifest.json", json.dumps(base_manifest, indent=2) + "\n")
    write(root, ".releases/alpha_service/version.txt", "1.0.0\n")
    write(root, ".releases/alpha_service/CHANGELOG.md", "# Changelog\n\n## 1.0.0\n")
    write(root, ".releases/beta_worker/version.txt", "0.1.0\n")
    base = commit(root, "base")

    def mutate() -> None:
        head_manifest = {
            ".releases/alpha_service": "1.1.0",
            ".releases/beta_worker": "0.2.0",
        }
        write(root, ".release-please-manifest.json", json.dumps(head_manifest, indent=2) + "\n")
        write(root, ".releases/alpha_service/version.txt", "1.1.0\n")
        write(root, ".releases/alpha_service/CHANGELOG.md", "# Changelog\n\n## 1.1.0\n")
        write(root, ".releases/beta_worker/version.txt", "0.2.0\n")
        write(root, ".releases/beta_worker/CHANGELOG.md", "# Changelog\n\n## 0.2.0\n")
        if extra_change:
            write(root, "release-please-config.json", '{"packages": {}}\n')

    pr_head, merge_sha = merge_pr(
        root,
        base=base,
        mutate=mutate,
        base_branch="main",
        head_branch=RELEASE_BRANCH,
        message="chore: release main",
    )
    return base, pr_head, merge_sha


def _run_action(
    cwd: Path,
    *,
    profile: str,
    branch: str,
    sha: str,
    attempt: str,
    context: dict,
    live: dict,
) -> dict[str, str]:
    action = yaml.safe_load(ACTION_FILE.read_text(encoding="utf-8"))
    script = action["runs"]["steps"][0]["with"]["script"]
    harness = r"""
const { strictGithub } = require(process.env.STRICT_FAKE);
const live = JSON.parse(process.env.LIVE_STATE);
const context = JSON.parse(process.env.GHA_CONTEXT);
const outputs = {};
const github = strictGithub({
  repos: {
    getBranch: async () => {
      if (live.apiError === 'repos.getBranch') throw new Error('api unavailable');
      return { data: live.branch };
    },
  },
  pulls: {
    get: async () => {
      if (live.apiError === 'pulls.get') throw new Error('api unavailable');
      return { data: live.pull };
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
            "RELEASE_SCOPE_PROFILE": profile,
            "RELEASE_SCOPE_BRANCH": branch,
            "RELEASE_SCOPE_SHA": sha,
            "GITHUB_RUN_ATTEMPT": attempt,
            "GHA_CONTEXT": json.dumps(context),
            "LIVE_STATE": json.dumps(live),
        },
    )
    return json.loads(completed.stdout)


def _valid_fixture(
    base: str,
    pr_head: str,
    merge_sha: str,
    *,
    default_branch: str = "main",
    head_branch: str = RELEASE_BRANCH,
):
    pr = {
        "number": PR_NUMBER,
        "state": "open",
        "merged": False,
        "mergeable": True,
        "merge_commit_sha": merge_sha,
        "labels": [{"name": "autorelease: pending"}],
        "base": {
            "ref": default_branch, "sha": base,
            "repo": {"id": 10, "full_name": FULL_REPO, "default_branch": default_branch},
        },
        "head": {"ref": head_branch, "sha": pr_head, "repo": {"id": 10, "full_name": FULL_REPO}},
    }
    context = {
        "eventName": "pull_request",
        "ref": f"refs/pull/{PR_NUMBER}/merge",
        "sha": merge_sha,
        "repo": {"owner": OWNER, "repo": REPO},
        "payload": {
            "repository": {"default_branch": default_branch},
            "pull_request": pr,
        },
    }
    live = {
        "pull": json.loads(json.dumps(pr)),
        "branch": {"commit": {"sha": base}},
        "apiError": None,
    }
    return context, live


@pytest.mark.parametrize("profile", ["python", "services"])
def test_release_scope_action_verifies_valid_python_and_services_prs(tmp_path: Path, profile: str) -> None:
    """INVARIANT: Valid first-attempt same-repo Release Please PRs emit release-only='true'."""
    if profile == "python":
        base, pr_head, merge_sha = _make_python_release_repo(tmp_path)
    else:
        base, pr_head, merge_sha = _make_services_release_repo(tmp_path)
    context, live = _valid_fixture(base, pr_head, merge_sha)
    outputs = _run_action(
        tmp_path,
        profile=profile,
        branch=RELEASE_BRANCH,
        sha=merge_sha,
        attempt="1",
        context=context,
        live=live,
    )
    assert outputs == {"release-only": "true"}


def test_release_scope_action_honors_non_main_default_branch(tmp_path: Path) -> None:
    """INVARIANT: Default branch is verified from repository metadata, not hardcoded to 'main'."""
    base, pr_head, merge_sha = _make_python_release_repo(tmp_path, default_branch="trunk")
    context, live = _valid_fixture(base, pr_head, merge_sha, default_branch="trunk")
    outputs = _run_action(
        tmp_path,
        profile="python",
        branch=RELEASE_BRANCH,
        sha=merge_sha,
        attempt="1",
        context=context,
        live=live,
    )
    assert outputs == {"release-only": "true"}


@pytest.mark.parametrize("depth, expected", [("1", "false"), ("2", "true")])
def test_release_scope_action_requires_both_merge_parents_in_shallow_checkouts(
    tmp_path: Path, depth: str, expected: str
) -> None:
    """INVARIANT: End-to-end action fails closed on fetch-depth: 1 and succeeds on fetch-depth: 2."""
    origin = tmp_path / "origin"
    base, pr_head, merge_sha = _make_python_release_repo(origin)
    clone = tmp_path / f"depth-{depth}"
    subprocess.run(["git", "clone", "-q", "--depth", depth, f"file://{origin.as_posix()}", str(clone)], check=True)
    context, live = _valid_fixture(base, pr_head, merge_sha)
    outputs = _run_action(
        clone,
        profile="python",
        branch=RELEASE_BRANCH,
        sha=merge_sha,
        attempt="1",
        context=context,
        live=live,
    )
    assert outputs == {"release-only": expected}


@pytest.mark.parametrize(
    "scenario",
    [
        "bad-profile",
        "empty-branch",
        "wrong-branch",
        "cross-profile",
        "event-push",
        "event-workflow-dispatch",
        "event-schedule",
        "wrong-workflow-ref",
        "retry-attempt-2",
        "payload-fork",
        "payload-deleted-fork",
        "live-fork-repo-id",
        "wrong-base-branch",
        "payload-test-full",
        "payload-test-affected-deep",
        "payload-labeled-test-smoke",
        "live-test-full",
        "stale-live-head",
        "stale-live-base",
        "stale-live-merge",
        "null-live-merge",
        "unmergeable-pr",
        "unknown-mergeability",
        "missing-labels",
        "stale-default-branch-tip",
        "default-branch-renamed",
        "closed-pr",
        "merged-pr",
        "api-error-pulls",
        "api-error-branch",
        "checked-out-head-not-merge",
        "dirty-tracked-checkout",
        "non-release-diff",
    ],
)
def test_release_scope_action_fails_closed_on_every_unsafe_or_uncertain_condition(tmp_path: Path, scenario: str) -> None:
    """INVARIANT: Any mismatch, staleness, override, fork, retry, API error, or non-release diff emits 'false'."""
    base, pr_head, merge_sha = _make_python_release_repo(tmp_path, extra_change=(scenario == "non-release-diff"))
    context, live = _valid_fixture(base, pr_head, merge_sha)
    profile = "python"
    branch = RELEASE_BRANCH
    attempt = "1"
    other_sha = "f" * 40

    if scenario == "bad-profile":
        profile = "unsupported"
    elif scenario == "empty-branch":
        branch = ""
    elif scenario == "wrong-branch":
        branch = "release-please--branches--other"
    elif scenario == "cross-profile":
        profile = "services"
    elif scenario == "event-push":
        context["eventName"] = "push"
    elif scenario == "event-workflow-dispatch":
        context["eventName"] = "workflow_dispatch"
    elif scenario == "event-schedule":
        context["eventName"] = "schedule"
    elif scenario == "wrong-workflow-ref":
        context["ref"] = f"refs/heads/{RELEASE_BRANCH}"
    elif scenario == "retry-attempt-2":
        attempt = "2"
    elif scenario == "payload-fork":
        context["payload"]["pull_request"]["head"]["repo"]["full_name"] = "fork-owner/example-repo"
    elif scenario == "payload-deleted-fork":
        context["payload"]["pull_request"]["head"]["repo"] = None
    elif scenario == "live-fork-repo-id":
        live["pull"]["head"]["repo"]["id"] = 999
    elif scenario == "wrong-base-branch":
        context["payload"]["pull_request"]["base"]["ref"] = "release/v1"
        live["pull"]["base"]["ref"] = "release/v1"
    elif scenario == "payload-test-full":
        context["payload"]["pull_request"]["labels"].append({"name": "test:full"})
    elif scenario == "payload-test-affected-deep":
        context["payload"]["pull_request"]["labels"].append({"name": "test:affected-deep"})
    elif scenario == "payload-labeled-test-smoke":
        context["payload"]["action"] = "labeled"
        context["payload"]["label"] = {"name": "test:smoke"}
    elif scenario == "live-test-full":
        live["pull"]["labels"].append({"name": "test:full"})
    elif scenario == "stale-live-head":
        live["pull"]["head"]["sha"] = other_sha
    elif scenario == "stale-live-base":
        live["pull"]["base"]["sha"] = other_sha
    elif scenario == "stale-live-merge":
        live["pull"]["merge_commit_sha"] = other_sha
    elif scenario == "null-live-merge":
        live["pull"]["merge_commit_sha"] = None
    elif scenario == "unknown-mergeability":
        live["pull"]["mergeable"] = None
    elif scenario == "missing-labels":
        del live["pull"]["labels"]
    elif scenario == "unmergeable-pr":
        live["pull"]["mergeable"] = False
    elif scenario == "stale-default-branch-tip":
        live["branch"]["commit"]["sha"] = other_sha
    elif scenario == "default-branch-renamed":
        live["pull"]["base"]["repo"]["default_branch"] = "develop"
    elif scenario == "closed-pr":
        live["pull"]["state"] = "closed"
    elif scenario == "merged-pr":
        live["pull"]["merged"] = True
    elif scenario == "api-error-pulls":
        live["apiError"] = "pulls.get"
    elif scenario == "api-error-branch":
        live["apiError"] = "repos.getBranch"
    elif scenario == "checked-out-head-not-merge":
        git(tmp_path, "checkout", "-q", pr_head)
    elif scenario == "dirty-tracked-checkout":
        write(tmp_path, "CHANGELOG.md", "# mutated in working tree\n")

    outputs = _run_action(
        tmp_path,
        profile=profile,
        branch=branch,
        sha=merge_sha,
        attempt=attempt,
        context=context,
        live=live,
    )
    assert outputs == {"release-only": "false"}


def test_release_scope_action_rejects_services_config_edit(tmp_path: Path) -> None:
    """INVARIANT: Services profile fails closed when release-please-config.json is touched."""
    base, pr_head, merge_sha = _make_services_release_repo(tmp_path, extra_change=True)
    context, live = _valid_fixture(base, pr_head, merge_sha)
    outputs = _run_action(
        tmp_path,
        profile="services",
        branch=RELEASE_BRANCH,
        sha=merge_sha,
        attempt="1",
        context=context,
        live=live,
    )
    assert outputs == {"release-only": "false"}
