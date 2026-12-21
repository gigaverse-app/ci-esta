"""End-to-end replay and invariant tests for release-only routing and publish checkpoints."""

# gv:test-dependency: .github/workflows/ci.yml
# gv:test-dependency: .github/workflows/release.yml
# gv:test-dependency: .github/test-lanes.json
# gv:test-dependency: actions/resolve-lane-evidence/merged.cjs
# gv:test-dependency: actions/resolve-lane-evidence/release_version.py
# gv:test-dependency: actions/validation-gate/gate.cjs
# gv:test-dependency: scripts/ci/check_release_version.py

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from ci_esta.testing.gha_expressions import evaluate
from scripts.ci.check_release_version import verify_release_version
from tests.testing.git_repo import commit, write

ROOT = Path(__file__).resolve().parents[2]
CI_WORKFLOW = ROOT / ".github/workflows/ci.yml"
RELEASE_WORKFLOW = ROOT / ".github/workflows/release.yml"
LANES_FILE = ROOT / ".github/test-lanes.json"
GATE = ROOT / "actions/validation-gate/gate.cjs"
STRICT_FAKE = ROOT / "tests/ci/github_rest_fake.cjs"
RELEASE_BRANCH = "release-please--branches--main--components--ci-esta"
REPO_FULL_NAME = "gigaverse-app/ci-esta"
OLD_VERSION = "1.44.1"
NEW_VERSION = "1.45.0"


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _step(workflow: dict, job_id: str, step_id: str) -> dict:
    return next(step for step in workflow["jobs"][job_id]["steps"] if step.get("id") == step_id)


def _git(repo: Path, *args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(repo), "-c", "user.name=Tests", "-c", "user.email=tests@example.invalid", *args],
        text=True,
    ).strip()


def _seed_release_repo(repo: Path, *, root_source: str = "editable") -> str:
    """Create a real Git repo with the real release-metadata layout and action dependencies."""
    _git(repo, "init", "-q", "-b", "main")
    for rel in (
        "actions/resolve-lane-evidence/release_version.py",
        "actions/resolve-lane-evidence/merged.cjs",
        "actions/resolve-incremental-pr-base/search.cjs",
    ):
        dest = repo / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / rel, dest)
    write(
        repo,
        "pyproject.toml",
        f'[project]\nname = "ci-esta"\nversion = "{OLD_VERSION}"\ndependencies = ["httpx>=0.28,<1"]\n',
    )
    write(
        repo,
        "uv.lock",
        (
            "version = 1\n"
            f'[[package]]\nname = "ci-esta"\nversion = "{OLD_VERSION}"\nsource = {{ {root_source} = "." }}\n'
            '[[package]]\nname = "httpx"\nversion = "0.28.1"\n'
        ),
    )
    write(repo, ".release-please-manifest.json", json.dumps({".": OLD_VERSION}, indent=2) + "\n")
    write(repo, "CHANGELOG.md", "# Changelog\n")
    write(repo, "src/ci_esta/cli.py", "def main() -> int:\n    return 0\n")
    return commit(repo)


def _apply_release_bump(repo: Path, version: str = NEW_VERSION) -> None:
    write(
        repo,
        "pyproject.toml",
        (repo / "pyproject.toml").read_text(encoding="utf-8").replace(f'version = "{OLD_VERSION}"', f'version = "{version}"', 1),
    )
    write(
        repo,
        "uv.lock",
        (repo / "uv.lock").read_text(encoding="utf-8").replace(f'version = "{OLD_VERSION}"', f'version = "{version}"', 1),
    )
    write(repo, ".release-please-manifest.json", json.dumps({".": version}, indent=2) + "\n")
    write(repo, "CHANGELOG.md", f"# Changelog\n\n## {version}\n\n* Feature\n")


def _run_release_scope_step(
    repo: Path,
    *,
    event_name: str,
    sha: str,
    ref: str,
    payload: dict,
    attempt: int = 1,
    associated_pr: dict | None = None,
) -> dict:
    """Execute the actual release-scope github-script step from ci.yml against real Git + strictGithub."""
    step = _step(_load(CI_WORKFLOW), "plan", "release-scope")
    runner = r"""
const { strictGithub } = require(process.env.STRICT_FAKE);
const assoc = JSON.parse(process.env.ASSOCIATED_PR);
const github = strictGithub({
  actions: {
    getWorkflowRun: async () => ({ data: { workflow_id: 42 } }),
    listWorkflowRuns: async () => ({ data: { workflow_runs: [] } }),
  },
  repos: {
    listPullRequestsAssociatedWithCommit: async () => ({ data: assoc ? [assoc] : [] }),
  },
  pulls: {
    get: async () => ({ data: assoc }),
  },
});
const outputs = {};
const warnings = [];
const infos = [];
const core = {
  setOutput: (k, v) => { outputs[k] = String(v); },
  warning: (m) => warnings.push(String(m)),
  info: (m) => infos.push(String(m)),
};
const context = {
  repo: { owner: 'gigaverse-app', repo: 'ci-esta' },
  runId: 100,
  eventName: process.env.EVENT_NAME,
  sha: process.env.CONTEXT_SHA,
  ref: process.env.CONTEXT_REF,
  payload: JSON.parse(process.env.EVENT_PAYLOAD),
};
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
new AsyncFunction('github', 'context', 'core', process.env.STEP_SCRIPT)(github, context, core)
  .then(() => console.log(JSON.stringify({ outputs, warnings, infos })))
  .catch((err) => { console.error(err); process.exit(1); });
"""
    env = os.environ | {
        "STRICT_FAKE": str(STRICT_FAKE),
        "STEP_SCRIPT": step["with"]["script"],
        "RELEASE_SCOPE_PROFILE": step["env"]["RELEASE_SCOPE_PROFILE"],
        "RELEASE_SCOPE_BRANCH": step["env"]["RELEASE_SCOPE_BRANCH"],
        "EVENT_NAME": event_name,
        "CONTEXT_SHA": sha,
        "CONTEXT_REF": ref,
        "EVENT_PAYLOAD": json.dumps(payload),
        "ASSOCIATED_PR": json.dumps(associated_pr),
        "GITHUB_RUN_ATTEMPT": str(attempt),
    }
    completed = subprocess.run(["node", "-e", runner], cwd=repo, capture_output=True, text=True, check=True, env=env)
    return json.loads(completed.stdout)


def _run_summary_step(tmp_path: Path, env_overrides: dict[str, str]) -> dict[str, str]:
    """Execute the actual plan summary normalization step from ci.yml."""
    step = _step(_load(CI_WORKFLOW), "plan", "summary")
    script = step["run"]
    match = re.search(r"python3 - <<'PY'\n(.*?)\nPY", script, re.DOTALL)
    assert match, "summary step must contain an inline python block"
    out_file = tmp_path / "github_output.txt"
    out_file.write_text("", encoding="utf-8")
    env = os.environ | {"GITHUB_OUTPUT": str(out_file)} | env_overrides
    subprocess.run([sys.executable, "-c", match.group(1)], env=env, check=True, capture_output=True, text=True)
    return dict(line.split("=", 1) for line in out_file.read_text(encoding="utf-8").splitlines() if "=" in line)


def _evaluate_ci_routing(plan_result: str, outputs: dict[str, str]) -> tuple[dict[str, bool], dict[str, bool]]:
    """Evaluate actual job admission `if:` and gate `required` JSON from ci.yml."""
    ci = _load(CI_WORKFLOW)
    context = {
        "cancelled": False,
        "needs": {"plan": {"result": plan_result, "outputs": outputs}},
    }
    admitted = {
        job_id: bool(evaluate(ci["jobs"][job_id]["if"], context))
        for job_id in ("tests", "compat", "contracts", "quint", "quality")
    }
    gate_step = next(step for step in ci["jobs"]["gate"]["steps"] if step.get("uses") == "./actions/validation-gate")
    required_template = gate_step["with"]["required"]
    rendered = re.sub(
        r"\$\{\{(.*?)\}\}",
        lambda m: json.dumps(evaluate(m.group(1), context)),
        required_template,
        flags=re.DOTALL,
    )
    required = json.loads(rendered)
    return admitted, required


def _gate_passes(needs: dict[str, dict[str, str]], required: dict[str, bool]) -> bool:
    script = (
        "const { validateGate } = require(process.argv[1]);"
        "validateGate(JSON.parse(process.argv[2]), JSON.parse(process.argv[3]));"
    )
    return (
        subprocess.run(
            ["node", "-e", script, str(GATE), json.dumps(needs), json.dumps(required)],
            capture_output=True,
        ).returncode
        == 0
    )


class TestReleaseScopeRealWorldReplay:
    """INVARIANT: release-scope admits ONLY verified same-repo Release Please version-only transitions."""

    def test_positive_pr_merge_replay_classifies_release_only(self, tmp_path: Path) -> None:
        base = _seed_release_repo(tmp_path)
        _git(tmp_path, "checkout", "-q", "-b", RELEASE_BRANCH)
        _apply_release_bump(tmp_path)
        pr_head = commit(tmp_path)
        # Synthesize GitHub's refs/pull/N/merge commit (parents: [base, pr_head]).
        _git(tmp_path, "checkout", "-q", base)
        _git(tmp_path, "merge", "--no-ff", "-q", "-m", "Merge release PR", pr_head)
        merge_sha = _git(tmp_path, "rev-parse", "HEAD")

        result = _run_release_scope_step(
            tmp_path,
            event_name="pull_request",
            sha=merge_sha,
            ref="refs/pull/361/merge",
            payload={
                "pull_request": {
                    "base": {"ref": "main", "sha": base, "repo": {"full_name": REPO_FULL_NAME}},
                    "head": {"ref": RELEASE_BRANCH, "sha": pr_head, "repo": {"full_name": REPO_FULL_NAME}},
                }
            },
        )
        assert result["outputs"]["release-only"] == "true"
        assert not result["warnings"]

    def test_positive_main_push_replay_classifies_release_only(self, tmp_path: Path) -> None:
        base = _seed_release_repo(tmp_path)
        _apply_release_bump(tmp_path)
        head = commit(tmp_path)
        assoc = {
            "number": 361,
            "merged": True,
            "merge_commit_sha": head,
            "base": {"ref": "main", "sha": base, "repo": {"full_name": REPO_FULL_NAME}},
            "head": {"ref": RELEASE_BRANCH, "sha": head, "repo": {"full_name": REPO_FULL_NAME}},
        }

        result = _run_release_scope_step(
            tmp_path,
            event_name="push",
            sha=head,
            ref="refs/heads/main",
            payload={"before": base},
            associated_pr=assoc,
        )
        assert result["outputs"]["release-only"] == "true"
        assert not result["warnings"]

    @pytest.mark.parametrize(
        "mutation",
        [
            "wrong-branch",
            "fork-pr",
            "wrong-base-ref",
            "source-change",
            "workflow-change",
            "dependency-bump",
            "manifest-mismatch",
            "version-decrease",
            "comment-edit",
            "not-merge-checkout",
        ],
    )
    def test_negative_pr_replays_refuse_release_only(self, tmp_path: Path, mutation: str) -> None:
        """Branch name alone never self-approves: any real change, fork, or mismatch returns false."""
        base = _seed_release_repo(tmp_path)
        branch = "feat/manual-bump" if mutation == "wrong-branch" else RELEASE_BRANCH
        _git(tmp_path, "checkout", "-q", "-b", branch)
        _apply_release_bump(tmp_path, version="1.44.0" if mutation == "version-decrease" else NEW_VERSION)
        if mutation == "source-change":
            write(tmp_path, "src/ci_esta/cli.py", "def main() -> int:\n    return 1\n")
        elif mutation == "workflow-change":
            write(tmp_path, ".github/workflows/ci.yml", "name: CI\n")
        elif mutation == "dependency-bump":
            write(
                tmp_path,
                "pyproject.toml",
                (tmp_path / "pyproject.toml").read_text(encoding="utf-8").replace("httpx>=0.28,<1", "httpx>=0.29,<1"),
            )
        elif mutation == "manifest-mismatch":
            write(tmp_path, ".release-please-manifest.json", '{".": "9.9.9"}\n')
        elif mutation == "comment-edit":
            write(tmp_path, "pyproject.toml", (tmp_path / "pyproject.toml").read_text(encoding="utf-8") + "# note\n")
        pr_head = commit(tmp_path)

        if mutation == "not-merge-checkout":
            checked_out = pr_head
        else:
            _git(tmp_path, "checkout", "-q", base)
            _git(tmp_path, "merge", "--no-ff", "-q", "-m", "Merge PR", pr_head)
            checked_out = _git(tmp_path, "rev-parse", "HEAD")

        result = _run_release_scope_step(
            tmp_path,
            event_name="pull_request",
            sha=checked_out,
            ref="refs/pull/999/merge",
            payload={
                "pull_request": {
                    "base": {
                        "ref": "staging" if mutation == "wrong-base-ref" else "main",
                        "sha": base,
                        "repo": {"full_name": REPO_FULL_NAME},
                    },
                    "head": {
                        "ref": branch,
                        "sha": pr_head,
                        "repo": {"full_name": "attacker/ci-esta" if mutation == "fork-pr" else REPO_FULL_NAME},
                    },
                }
            },
        )
        assert result["outputs"]["release-only"] == "false"

    @pytest.mark.parametrize("mutation", ["non-release-pr", "source-change", "multi-commit-push", "rerun-attempt", "non-main-ref"])
    def test_negative_push_replays_refuse_release_only(self, tmp_path: Path, mutation: str) -> None:
        base = _seed_release_repo(tmp_path)
        if mutation == "multi-commit-push":
            write(tmp_path, "src/ci_esta/cli.py", "def main() -> int:\n    return 2\n")
            commit(tmp_path)
        _apply_release_bump(tmp_path)
        if mutation == "source-change":
            write(tmp_path, "src/ci_esta/cli.py", "def main() -> int:\n    return 3\n")
        head = commit(tmp_path)
        assoc = {
            "number": 362,
            "merged": True,
            "merge_commit_sha": head,
            "base": {"ref": "main", "sha": base, "repo": {"full_name": REPO_FULL_NAME}},
            "head": {
                "ref": "feat/other" if mutation == "non-release-pr" else RELEASE_BRANCH,
                "sha": head,
                "repo": {"full_name": REPO_FULL_NAME},
            },
        }
        result = _run_release_scope_step(
            tmp_path,
            event_name="push",
            sha=head,
            ref="refs/heads/release" if mutation == "non-main-ref" else "refs/heads/main",
            payload={"before": base},
            attempt=2 if mutation == "rerun-attempt" else 1,
            associated_pr=assoc,
        )
        assert result["outputs"]["release-only"] == "false"


class TestPlanSummaryAndGateRouting:
    """INVARIANT: plan outputs, job admission, and Validation gate agree across every event."""

    def test_summary_lane_keys_match_configured_lanes_file(self, tmp_path: Path) -> None:
        configured = set(json.loads(LANES_FILE.read_text(encoding="utf-8"))["lanes"])
        full = _run_summary_step(tmp_path, {"FULL_CHECKPOINT": "true"})
        release_only = _run_summary_step(tmp_path, {"FULL_CHECKPOINT": "false", "RELEASE_ONLY": "true"})
        assert set(json.loads(full["lanes"])) == configured
        assert set(json.loads(release_only["lanes"])) == configured
        assert full == {
            "release-only": "false",
            "lanes": '{"quint":true,"tests":true,"package":true}',
            "mode": "full",
            "files": '["tests"]',
        }
        assert release_only == {
            "release-only": "true",
            "lanes": '{"quint":false,"tests":false,"package":true}',
            "mode": "none",
            "files": "[]",
        }

    def test_summary_handles_scoped_pr_weekly_checkpoint_and_fallback(self, tmp_path: Path) -> None:
        scoped = _run_summary_step(
            tmp_path,
            {
                "FULL_CHECKPOINT": "false",
                "RELEASE_ONLY": "false",
                "SELECTION_LANES": '{"quint":false,"tests":true,"package":true}',
                "SELECTION_BASE": "a" * 40,
                "FILE_MODE": "scoped",
                "FILE_ROOTS_JSON": '["tests/ci/test_release_checkpoint.py"]',
            },
        )
        assert scoped["mode"] == "scoped"
        assert json.loads(scoped["files"]) == ["tests/ci/test_release_checkpoint.py"]

        weekly = _run_summary_step(
            tmp_path,
            {
                "FULL_CHECKPOINT": "false",
                "RELEASE_ONLY": "false",
                "SELECTION_LANES": '{"quint":true,"tests":true,"package":true}',
                "SELECTION_BASE": "",
                "FILE_MODE": "",
                "FILE_ROOTS_JSON": "",
            },
        )
        assert weekly["mode"] == "full"
        assert json.loads(weekly["files"]) == ["tests"]

        broken_files = _run_summary_step(
            tmp_path,
            {
                "FULL_CHECKPOINT": "false",
                "RELEASE_ONLY": "false",
                "SELECTION_LANES": '{"quint":false,"tests":true,"package":true}',
                "SELECTION_BASE": "a" * 40,
                "FILE_MODE": "",
                "FILE_ROOTS_JSON": "",
            },
        )
        assert broken_files["mode"] == "full"
        assert json.loads(broken_files["files"]) == ["tests"]

    def test_release_only_skips_regression_and_quint_while_gate_enforces_quality(self) -> None:
        outputs = {
            "lanes": '{"quint":false,"tests":false,"package":true}',
            "release-only": "true",
            "reused": "{}",
        }
        admitted, required = _evaluate_ci_routing("success", outputs)
        assert admitted == {"tests": False, "compat": False, "contracts": False, "quint": False, "quality": True}
        assert required == {
            "plan": True,
            "quality": True,
            "quint": False,
            "tests": False,
            "compat": False,
            "contracts": False,
        }
        needs_ok = {
            "plan": {"result": "success"},
            "quality": {"result": "success"},
            "tests": {"result": "skipped"},
            "compat": {"result": "skipped"},
            "contracts": {"result": "skipped"},
            "quint": {"result": "skipped"},
        }
        assert _gate_passes(needs_ok, required)
        assert not _gate_passes(needs_ok | {"quality": {"result": "failure"}}, required)
        assert not _gate_passes(needs_ok | {"quality": {"result": "skipped"}}, required)

    def test_feature_pr_without_quint_inputs_skips_quint_and_requires_tests(self) -> None:
        outputs = {
            "lanes": '{"quint":false,"tests":true,"package":true}',
            "release-only": "false",
            "reused": "{}",
        }
        admitted, required = _evaluate_ci_routing("success", outputs)
        assert admitted == {"tests": True, "compat": True, "contracts": True, "quint": False, "quality": True}
        assert required["quint"] is False
        assert required["tests"] is True and required["compat"] is True and required["contracts"] is True
        needs_ok = {
            "plan": {"result": "success"},
            "quality": {"result": "success"},
            "tests": {"result": "success"},
            "compat": {"result": "success"},
            "contracts": {"result": "success"},
            "quint": {"result": "skipped"},
        }
        assert _gate_passes(needs_ok, required)
        assert not _gate_passes(needs_ok | {"tests": {"result": "skipped"}}, required)

    def test_trusted_publish_requires_both_pythons_contracts_quint_and_quality(self) -> None:
        outputs = {
            "lanes": '{"quint":true,"tests":true,"package":true}',
            "release-only": "false",
            "reused": "{}",
        }
        admitted, required = _evaluate_ci_routing("success", outputs)
        assert all(admitted.values())
        assert all(required.values())
        needs_all = {k: {"result": "success"} for k in required}
        assert _gate_passes(needs_all, required)
        for job_id in ("tests", "compat", "contracts", "quint", "quality"):
            assert not _gate_passes(needs_all | {job_id: {"result": "skipped"}}, required)

    def test_planner_failure_runs_every_job_and_fails_gate(self) -> None:
        admitted, required = _evaluate_ci_routing("failure", {})
        assert all(admitted.values())
        assert all(required.values())
        needs = {k: {"result": "failure" if k == "plan" else "success"} for k in required}
        assert not _gate_passes(needs, required)

    def test_reused_quint_and_test_lanes_skip_cleanly_while_rejecting_failures(self) -> None:
        outputs = {
            "lanes": '{"quint":true,"tests":true,"package":true}',
            "release-only": "false",
            "reused": '{"tests":true,"compat":true,"contracts":true,"quint":true}',
        }
        admitted, required = _evaluate_ci_routing("success", outputs)
        assert admitted == {"tests": False, "compat": False, "contracts": False, "quint": False, "quality": True}
        assert required == {
            "plan": True,
            "quality": True,
            "quint": False,
            "tests": False,
            "compat": False,
            "contracts": False,
        }
        needs_reused = {
            "plan": {"result": "success"},
            "quality": {"result": "success"},
            "tests": {"result": "skipped"},
            "compat": {"result": "skipped"},
            "contracts": {"result": "skipped"},
            "quint": {"result": "skipped"},
        }
        assert _gate_passes(needs_reused, required)
        # Even when a lane is waived by reuse, a failed execution can never pass the gate.
        assert not _gate_passes(needs_reused | {"quint": {"result": "failure"}}, required)

    @pytest.mark.parametrize(
        "plan_result, outputs, expected_package",
        [
            ("success", {"release-only": "true", "lanes": '{"quint":false,"tests":false,"package":true}'}, True),
            ("success", {"release-only": "false", "lanes": '{"quint":false,"tests":false,"package":false}'}, False),
            ("failure", {"release-only": "false", "lanes": ""}, True),
        ],
        ids=["release-only", "docs-only", "planner-failed"],
    )
    def test_quality_packaging_and_version_check_admission(
        self, plan_result: str, outputs: dict[str, str], expected_package: bool
    ) -> None:
        ci = _load(CI_WORKFLOW)
        context = {"needs": {"plan": {"result": plan_result, "outputs": outputs}}}
        package_steps = [
            step
            for step in ci["jobs"]["quality"]["steps"]
            if step.get("name") in {"Verify release version consistency", "Build distributions", "Verify installed wheel"}
            or str(step.get("uses", "")).startswith("actions/upload-artifact@")
        ]
        assert len(package_steps) == 4
        for step in package_steps:
            assert evaluate(step["if"], context) is expected_package

    def test_docs_only_skips_evidence_api_lookups(self) -> None:
        ci = _load(CI_WORKFLOW)
        evidence_if = _step(ci, "plan", "evidence")["if"]
        base_ctx = {
            "inputs": {"full-checkpoint": False},
            "steps": {
                "release-scope": {"outputs": {"release-only": "false"}},
                "summary": {"outputs": {"lanes": '{"quint":false,"tests":false,"package":false}'}},
            },
            "github": {"event_name": "pull_request", "event": {"pull_request": {"labels": []}}},
        }
        assert not evaluate(evidence_if, base_ctx)
        base_ctx["steps"]["summary"]["outputs"]["lanes"] = '{"quint":true,"tests":false,"package":false}'
        assert evaluate(evidence_if, base_ctx)

    def test_test_full_label_and_manual_or_publish_events_disable_release_scope(self) -> None:
        ci = _load(CI_WORKFLOW)
        cond = _step(ci, "plan", "release-scope")["if"]
        assert evaluate(
            cond,
            {
                "inputs": {"full-checkpoint": False},
                "github": {
                    "run_attempt": 1,
                    "event_name": "pull_request",
                    "event": {"pull_request": {"labels": []}},
                },
            },
        )
        assert not evaluate(
            cond,
            {
                "inputs": {"full-checkpoint": False},
                "github": {
                    "run_attempt": 1,
                    "event_name": "pull_request",
                    "event": {"pull_request": {"labels": [{"name": "test:full"}]}},
                },
            },
        )
        assert not evaluate(
            cond,
            {
                "inputs": {"full-checkpoint": True},
                "github": {"run_attempt": 1, "event_name": "release", "event": {}},
            },
        )
        assert not evaluate(
            cond,
            {
                "inputs": {"full-checkpoint": False},
                "github": {"run_attempt": 1, "event_name": "workflow_dispatch", "event": {}},
            },
        )


class TestPublishWorkflowAndVersionCheck:
    """INVARIANT: Publish enforces tag/version consistency, full dual-Python checks, and isolated OIDC upload."""

    def test_release_workflow_retains_trusted_publish_isolation_and_full_checkpoint(self) -> None:
        release = _load(RELEASE_WORKFLOW)
        assert release["jobs"]["checks"]["uses"] == "./.github/workflows/ci.yml"
        assert release["jobs"]["checks"]["with"] == {"full-checkpoint": True}
        assert release["jobs"]["checks"]["needs"] == "validate-tag"

        publish = release["jobs"]["publish"]
        assert publish["needs"] == "checks"
        assert publish["environment"]["name"] == "pypi"
        assert publish["permissions"] == {"id-token": "write"}
        uses = [step.get("uses", "") for step in publish["steps"]]
        assert not any("checkout" in ref for ref in uses), "publish job must not check out repository code"
        assert any(ref.startswith("actions/download-artifact@") for ref in uses)
        assert any(ref == "pypa/gh-action-pypi-publish@release/v1" for ref in uses)

    @pytest.mark.parametrize("root_source", ["editable", "virtual"])
    def test_version_consistency_accepts_matching_stable_and_tag(self, tmp_path: Path, root_source: str) -> None:
        write(tmp_path, "pyproject.toml", '[project]\nname = "Example__Pkg"\nversion = "1.45.0"\n')
        write(
            tmp_path,
            "uv.lock",
            f'version = 1\n[[package]]\nname = "example-pkg"\nversion = "1.45.0"\nsource = {{ {root_source} = "." }}\n',
        )
        write(tmp_path, ".release-please-manifest.json", '{".": "1.45.0"}\n')
        assert verify_release_version(tmp_path, ref="refs/tags/v1.45.0", require_manifest=True) == "1.45.0"

    def test_version_consistency_allows_prerelease_without_manifest_bump(self, tmp_path: Path) -> None:
        write(tmp_path, "pyproject.toml", '[project]\nname = "ci-esta"\nversion = "1.46.0rc1"\n')
        write(
            tmp_path,
            "uv.lock",
            'version = 1\n[[package]]\nname = "ci-esta"\nversion = "1.46.0rc1"\nsource = { editable = "." }\n',
        )
        write(tmp_path, ".release-please-manifest.json", '{".": "1.45.0"}\n')
        assert verify_release_version(tmp_path, ref="refs/tags/v1.46.0rc1") == "1.46.0rc1"
        with pytest.raises(ValueError, match="Version mismatch"):
            verify_release_version(tmp_path, require_manifest=True)

    @pytest.mark.parametrize(
        "defect, match",
        [
            ("lock-version", "uv.lock has"),
            ("manifest-version", "release-please-manifest"),
            ("wrong-ref", "version-matching tag"),
            ("non-root-source", "root editable or virtual"),
            ("duplicate-root", "exactly one entry"),
        ],
    )
    def test_version_consistency_rejects_inconsistent_metadata(self, tmp_path: Path, defect: str, match: str) -> None:
        write(tmp_path, "pyproject.toml", '[project]\nname = "ci-esta"\nversion = "1.45.0"\n')
        lock_version = "1.44.1" if defect == "lock-version" else "1.45.0"
        source = '{ registry = "https://pypi.org/simple" }' if defect == "non-root-source" else '{ editable = "." }'
        lock = f'version = 1\n[[package]]\nname = "ci-esta"\nversion = "{lock_version}"\nsource = {source}\n'
        if defect == "duplicate-root":
            lock += '[[package]]\nname = "ci_esta"\nversion = "1.45.0"\nsource = { editable = "." }\n'
        write(tmp_path, "uv.lock", lock)
        manifest_version = "1.44.1" if defect == "manifest-version" else "1.45.0"
        write(tmp_path, ".release-please-manifest.json", json.dumps({".": manifest_version}))
        ref = "refs/tags/v1.44.1" if defect == "wrong-ref" else "refs/tags/v1.45.0"
        with pytest.raises(ValueError, match=match):
            verify_release_version(tmp_path, ref=ref, require_manifest=True)

    def test_validate_tag_cli_and_workflow_command_end_to_end(self, tmp_path: Path) -> None:
        """Execute the real check_release_version.py CLI matching release.yml validate-tag."""
        release = _load(RELEASE_WORKFLOW)
        validate_step = release["jobs"]["validate-tag"]["steps"][1]
        assert "scripts/ci/check_release_version.py --ref" in validate_step["run"]

        write(tmp_path, "pyproject.toml", '[project]\nname = "ci-esta"\nversion = "1.45.0"\n')
        write(
            tmp_path,
            "uv.lock",
            'version = 1\n[[package]]\nname = "ci-esta"\nversion = "1.45.0"\nsource = { editable = "." }\n',
        )
        write(tmp_path, ".release-please-manifest.json", '{".": "1.45.0"}\n')

        ok = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts/ci/check_release_version.py"),
                "--root",
                str(tmp_path),
                "--ref",
                "refs/tags/v1.45.0",
                "--require-manifest",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert ok.returncode == 0, ok.stderr
        assert "Verified consistent release version 1.45.0" in ok.stdout

        bad = subprocess.run(
            [
                sys.executable,
                str(ROOT / "scripts/ci/check_release_version.py"),
                "--root",
                str(tmp_path),
                "--ref",
                "refs/tags/v1.44.1",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        assert bad.returncode == 1
        assert "Release version check failed:" in bad.stderr
