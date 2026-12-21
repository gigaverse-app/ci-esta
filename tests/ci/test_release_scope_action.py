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
RELEASE_VERSION = "1.45.0"
OWNER = "example-org"
REPO = "example-repo"
FULL_REPO = f"{OWNER}/{REPO}"
PR_NUMBER = 361
COVERAGE_OVERRIDE_LABEL = "run-coverage"
RISK_OVERRIDE_PREFIX = "risk:"
RISK_SECURITY_LABEL = "risk:security"


def _make_python_release_repo(
    root: Path,
    *,
    default_branch: str = "main",
    extra_change: bool = False,
    profile: str = "python",
    skip_member_bump: bool = False,
) -> tuple[str, str, str]:
    subprocess.run(["git", "init", "-q", "-b", default_branch, str(root)], check=True)
    project = '[project]\nname = "example-pkg"\nversion = "1.44.1"\n'
    lock = 'version = 1\n[[package]]\nname = "example-pkg"\nversion = "1.44.1"\nsource = { editable = "." }\n'
    member_project = '[project]\nname = "example-member"\nversion = "1.44.1"\n'
    if profile == "python-workspace":
        project += '\n[tool.uv.workspace]\nmembers = ["declarations"]\n'
        lock = (
            'version = 1\n[manifest]\nmembers = ["example-pkg", "example-member"]\n'
            '[[package]]\nname = "example-pkg"\nversion = "1.44.1"\nsource = { editable = "." }\n'
            '[[package]]\nname = "example-member"\nversion = "1.44.1"\nsource = { editable = "declarations" }\n'
        )
        write(root, "declarations/pyproject.toml", member_project)
    write(root, "pyproject.toml", project)
    write(root, "uv.lock", lock)
    write(root, ".release-please-manifest.json", '{".": "1.44.1"}\n')
    write(root, "CHANGELOG.md", "# Changelog\n")
    module = "src/example_pkg/__init__.py"
    if profile == "python-module":
        write(root, module, '__version__ = "1.44.1"\n')
    base = commit(root, "base")

    def mutate() -> None:
        if profile == "python-module":
            write(root, module, '__version__ = "1.45.0"\n')
        if profile == "python-workspace" and not skip_member_bump:
            write(root, "declarations/pyproject.toml", member_project.replace("1.44.1", "1.45.0"))
        if profile != "simple":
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
    allow_approved: str = "false",
    override_labels: str | None = None,
    override_label_prefixes: str | None = None,
) -> dict[str, str]:
    action = yaml.safe_load(ACTION_FILE.read_text(encoding="utf-8"))
    script = action["runs"]["steps"][0]["with"]["script"]
    inputs = action["inputs"]
    effective_override_labels = (
        inputs["override-labels"]["default"] if override_labels is None else override_labels
    )
    effective_override_prefixes = (
        inputs["override-label-prefixes"]["default"]
        if override_label_prefixes is None
        else override_label_prefixes
    )
    harness = r"""
const { strictGithub } = require(process.env.STRICT_FAKE);
const live = JSON.parse(process.env.LIVE_STATE);
const context = JSON.parse(process.env.GHA_CONTEXT);
const outputs = {};
function attempt({owner, repo, run_id, attempt_number}) {
  if (owner !== context.repo.owner || repo !== context.repo.repo || run_id !== context.runId || attempt_number !== 1)
    throw new Error('wrong attempt lookup');
}
const github = strictGithub({
  actions: {
    getWorkflowRunAttempt: async args => { attempt(args); return {data: live.first}; },
    listJobsForWorkflowRunAttempt: async args => {
      attempt(args);
      if (live.apiError === 'jobs') throw new Error('forbidden');
      return {data: live.jobs};
    },
  },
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
            "RELEASE_SCOPE_ALLOW_APPROVED": allow_approved,
            "RELEASE_SCOPE_OVERRIDE_LABELS": effective_override_labels,
            "RELEASE_SCOPE_OVERRIDE_LABEL_PREFIXES": effective_override_prefixes,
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


@pytest.mark.parametrize("profile", ["python", "services", "simple", "python-module", "python-workspace"])
def test_release_scope_action_verifies_each_release_profile(tmp_path: Path, profile: str) -> None:
    """INVARIANT: Valid first-attempt same-repo Release Please PRs emit release-only='true' and the single version if available."""
    if profile != "services":
        base, pr_head, merge_sha = _make_python_release_repo(tmp_path, profile=profile)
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
    expected_version = RELEASE_VERSION if profile != "services" else ""
    assert outputs == {"release-only": "true", "version": expected_version}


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
    assert outputs == {"release-only": "true", "version": RELEASE_VERSION}


@pytest.mark.parametrize(
    "depth, expected, expected_version",
    [("1", "false", ""), ("2", "true", RELEASE_VERSION)],
)
def test_release_scope_action_requires_both_merge_parents_in_shallow_checkouts(
    tmp_path: Path, depth: str, expected: str, expected_version: str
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
    assert outputs == {"release-only": expected, "version": expected_version}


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
    assert outputs == {"release-only": "false", "version": ""}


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
    assert outputs == {"release-only": "false", "version": ""}


@pytest.mark.parametrize(
    "case",
    [
        "workspace-under-python-profile",
        "python-under-workspace-profile",
        "workspace-code-edit",
        "workspace-missing-member-bump",
        "workspace-override-label",
    ],
)
def test_release_scope_action_fails_closed_for_python_workspace_controls(tmp_path: Path, case: str) -> None:
    """INVARIANT: python-workspace is strictly isolated from python and fails closed on extra edits, partial bumps, or override labels."""
    repo_profile = "python" if case == "python-under-workspace-profile" else "python-workspace"
    action_profile = "python" if case == "workspace-under-python-profile" else "python-workspace"
    base, pr_head, merge_sha = _make_python_release_repo(
        tmp_path,
        profile=repo_profile,
        extra_change=(case == "workspace-code-edit"),
        skip_member_bump=(case == "workspace-missing-member-bump"),
    )
    context, live = _valid_fixture(base, pr_head, merge_sha)
    if case == "workspace-override-label":
        live["pull"]["labels"].append({"name": "test:full"})
    outputs = _run_action(
        tmp_path,
        profile=action_profile,
        branch=RELEASE_BRANCH,
        sha=merge_sha,
        attempt="1",
        context=context,
        live=live,
    )
    assert outputs == {"release-only": "false", "version": ""}


def test_release_scope_action_shared_case_override_controls_and_stale_base(tmp_path: Path) -> None:
    """INVARIANT: Exact Python release emits real version; extra overrides apply only when configured; stale base emits no version."""
    base, pr_head, merge_sha = _make_python_release_repo(tmp_path)
    other_sha = "e" * 40

    # 1. Baseline: first-attempt exact merge version-only on live default branch -> true + real version.
    context, live = _valid_fixture(base, pr_head, merge_sha)
    assert _run_action(
        tmp_path,
        profile="python",
        branch=RELEASE_BRANCH,
        sha=merge_sha,
        attempt="1",
        context=context,
        live=live,
    ) == {"release-only": "true", "version": RELEASE_VERSION}

    # 2. Control: live run-coverage + risk:security WITHOUT additional override inputs stays release-only.
    context_live_labels, live_with_extra = _valid_fixture(base, pr_head, merge_sha)
    live_with_extra["pull"]["labels"].extend(
        [{"name": COVERAGE_OVERRIDE_LABEL}, {"name": RISK_SECURITY_LABEL}]
    )
    assert _run_action(
        tmp_path,
        profile="python",
        branch=RELEASE_BRANCH,
        sha=merge_sha,
        attempt="1",
        context=context_live_labels,
        live=live_with_extra,
    ) == {"release-only": "true", "version": RELEASE_VERSION}

    # 3. Configured exact override label added live after trigger -> false + empty version.
    context_cov, live_cov = _valid_fixture(base, pr_head, merge_sha)
    live_cov["pull"]["labels"].append({"name": COVERAGE_OVERRIDE_LABEL})
    assert _run_action(
        tmp_path,
        profile="python",
        branch=RELEASE_BRANCH,
        sha=merge_sha,
        attempt="1",
        context=context_cov,
        live=live_cov,
        override_labels=f"\n  {COVERAGE_OVERRIDE_LABEL.upper()} \r\n",
    ) == {"release-only": "false", "version": ""}

    # 4. Configured override prefix added live after trigger -> false + empty version.
    context_risk, live_risk = _valid_fixture(base, pr_head, merge_sha)
    live_risk["pull"]["labels"].append({"name": RISK_SECURITY_LABEL})
    assert _run_action(
        tmp_path,
        profile="python",
        branch=RELEASE_BRANCH,
        sha=merge_sha,
        attempt="1",
        context=context_risk,
        live=live_risk,
        override_label_prefixes=f"  {RISK_OVERRIDE_PREFIX.upper()}\n\n",
    ) == {"release-only": "false", "version": ""}

    # 5. Stale base (both PR base SHA and default branch tip) -> false + empty version.
    context_stale_pr, live_stale_pr = _valid_fixture(base, pr_head, merge_sha)
    live_stale_pr["pull"]["base"]["sha"] = other_sha
    assert _run_action(
        tmp_path,
        profile="python",
        branch=RELEASE_BRANCH,
        sha=merge_sha,
        attempt="1",
        context=context_stale_pr,
        live=live_stale_pr,
    ) == {"release-only": "false", "version": ""}

    context_stale_tip, live_stale_tip = _valid_fixture(base, pr_head, merge_sha)
    live_stale_tip["branch"]["commit"]["sha"] = other_sha
    assert _run_action(
        tmp_path,
        profile="python",
        branch=RELEASE_BRANCH,
        sha=merge_sha,
        attempt="1",
        context=context_stale_tip,
        live=live_stale_tip,
    ) == {"release-only": "false", "version": ""}


def test_release_scope_action_enforces_overrides_across_payload_event_and_live_sources(tmp_path: Path) -> None:
    """INVARIANT: Configured labels/prefixes and non-optional test:* are checked on payload, event label, and live PR."""
    base, pr_head, merge_sha = _make_python_release_repo(tmp_path)
    exact_config = f"  \n {COVERAGE_OVERRIDE_LABEL} \r\n force-full \n"
    prefix_config = f"\n  {RISK_OVERRIDE_PREFIX} \r\n"

    for source in ("payload", "event", "live"):
        for label_name in (
            f"  {COVERAGE_OVERRIDE_LABEL.upper()} ",
            "Risk:Security",
            "TEST:full",
        ):
            context, live = _valid_fixture(base, pr_head, merge_sha)
            if source == "payload":
                context["payload"]["pull_request"]["labels"].append({"name": label_name})
            elif source == "event":
                context["payload"]["action"] = "labeled"
                context["payload"]["label"] = {"name": label_name}
            else:
                live["pull"]["labels"].append({"name": label_name})

            outputs = _run_action(
                tmp_path,
                profile="python",
                branch=RELEASE_BRANCH,
                sha=merge_sha,
                attempt="1",
                context=context,
                live=live,
                override_labels=exact_config,
                override_label_prefixes=prefix_config,
            )
            assert outputs == {"release-only": "false", "version": ""}, (source, label_name)

    # Negative controls: blank lines, near-miss exact label, and non-prefix substring stay release-only.
    context_near, live_near = _valid_fixture(base, pr_head, merge_sha)
    near_labels = [{"name": f"{COVERAGE_OVERRIDE_LABEL}-extra"}, {"name": f"low-{RISK_SECURITY_LABEL}"}]
    context_near["payload"]["pull_request"]["labels"].extend(near_labels)
    live_near["pull"]["labels"].extend(near_labels)
    assert _run_action(
        tmp_path,
        profile="python",
        branch=RELEASE_BRANCH,
        sha=merge_sha,
        attempt="1",
        context=context_near,
        live=live_near,
        override_labels=exact_config,
        override_label_prefixes=prefix_config,
    ) == {"release-only": "true", "version": RELEASE_VERSION}

    # Whitespace-only override inputs must not match ordinary labels (no empty-string prefix trap).
    context_blank, live_blank = _valid_fixture(base, pr_head, merge_sha)
    assert _run_action(
        tmp_path,
        profile="python",
        branch=RELEASE_BRANCH,
        sha=merge_sha,
        attempt="1",
        context=context_blank,
        live=live_blank,
        override_labels="  \n\r\n  ",
        override_label_prefixes=" \n  \t \n",
    ) == {"release-only": "true", "version": RELEASE_VERSION}


def test_release_scope_action_keeps_new_inputs_optional_and_preserves_legacy_contract() -> None:
    """INVARIANT: Additive inputs are optional with empty defaults; required inputs and pinned action ref stay unchanged."""
    action = yaml.safe_load(ACTION_FILE.read_text(encoding="utf-8"))
    inputs = action["inputs"]
    required_inputs = {name for name, spec in inputs.items() if spec.get("required") is True}
    assert required_inputs == {"profile", "branch"}
    assert inputs["allow-approved-first-run"]["default"] == "false"
    assert action["runs"]["steps"][0]["env"]["RELEASE_SCOPE_ALLOW_APPROVED"] == "${{ inputs.allow-approved-first-run }}"
    for name in ("override-labels", "override-label-prefixes"):
        assert inputs[name]["required"] is False
        assert inputs[name]["default"] == ""
    outputs = action["outputs"]
    assert set(outputs) == {"release-only", "version"}
    assert outputs["release-only"]["value"] == "${{ steps.scope.outputs.release-only }}"
    assert outputs["version"]["value"] == "${{ steps.scope.outputs.version }}"
    assert action["runs"]["steps"][0]["uses"] == "actions/github-script@v9.0.0"

def test_approved_bot_release_requires_an_empty_blocked_first_attempt(tmp_path: Path) -> None:
    profile = "python-module"
    base, head, merge = _make_python_release_repo(tmp_path, profile=profile)
    context, live = _valid_fixture(base, head, merge)
    context["runId"] = 100
    bot = {"login": "github-actions[bot]"}
    context["payload"]["pull_request"]["user"] = bot
    repo = {"full_name": f"{OWNER}/{REPO}"}
    first = {
        "id": 100, "run_attempt": 1, "event": "pull_request", "status": "completed",
        "conclusion": "action_required", "actor": bot, "head_sha": head,
        "head_branch": RELEASE_BRANCH, "repository": repo, "head_repository": repo,
        "pull_requests": [{"number": PR_NUMBER}],
    }
    empty = {"total_count": 0, "jobs": []}
    live.update(first=first, jobs=empty)

    def check(*, attempt: str = "2", enabled: str = "true", **changes: object) -> dict[str, str]:
        return _run_action(
            tmp_path, profile=profile, branch=RELEASE_BRANCH, sha=merge, attempt=attempt,
            context=context, live=live | changes, allow_approved=enabled,
        )

    rejected = {"release-only": "false", "version": ""}
    assert check() == {"release-only": "true", "version": RELEASE_VERSION}
    assert check(enabled="false") == rejected
    assert check(attempt="3") == rejected
    for mismatch in (
        {"conclusion": "failure"}, {"conclusion": "success"}, {"conclusion": "cancelled"},
        {"actor": {"login": "user"}}, {"head_repository": {"full_name": "fork/project"}},
        {"event": "push"}, {"status": "in_progress"}, {"head_branch": "unrelated"},
        {"pull_requests": [{"number": PR_NUMBER + 1}]}, {"repository": {}},
        {"head_sha": base}, {"id": 101}, {"run_attempt": 2}, {"pull_requests": []},
    ):
        assert check(first=first | mismatch) == rejected, mismatch
    for jobs in ({"jobs": []}, {"total_count": 1, "jobs": []}, {"total_count": 0, "jobs": [{}]}):
        assert check(jobs=jobs) == rejected
    assert check(apiError="jobs") == rejected
    assert check(pull=live["pull"] | {"labels": [{"name": "test:full"}]}) == rejected
    assert check(branch={"commit": {"sha": head}}) == rejected
    context["payload"]["pull_request"]["user"] = {"login": "other"}
    assert check() == rejected
