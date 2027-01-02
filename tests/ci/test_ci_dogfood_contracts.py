"""Contract tests pinning CI-esta's self-dogfooding in its own workflows."""

# gv:test-dependency: .github/workflows/ci.yml
# gv:test-dependency: .github/workflows/docs.yml
# gv:test-dependency: .github/workflows/dry-lint.yml
# gv:test-dependency: .github/workflows/dry-lint-judge.yml
# gv:test-dependency: .github/workflows/public-actions.yml
# gv:test-dependency: .github/workflows/release.yml
# gv:test-dependency: .github/workflows/timing-history-example.yml
# gv:test-dependency: .github/ci-lanes.json
# gv:test-dependency: .github/public-actions-lanes.json
# gv:test-dependency: actions/resolve-lane-evidence/per_lane_inputs.py

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
import yaml

from ci_esta.resources import load_per_lane_inputs
from ci_esta.testing.canary_run import MAX_STAGED_FILES
from ci_esta.testing.gha_expressions import evaluate
from ci_esta.workflow_contracts import missing_job_permissions

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"


def _load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def test_ci_test_suite_dogfoods_failed_first_and_preserves_receipt_and_timings() -> None:
    """INVARIANT: Test suite resolves previous failures, runs canary first, uploads JUnit on failure, and keeps receipts."""
    ci = _load("ci.yml")
    tests_job = ci["jobs"]["tests"]
    steps = tests_job["steps"]

    assert missing_job_permissions(ci, tests_job, {"actions": "read"}) == []

    resolve_idx = next(
        i for i, step in enumerate(steps) if step.get("uses") == "./actions/resolve-previous-failures"
    )
    resolve_step = steps[resolve_idx]
    resolve_id = resolve_step["id"]
    resolve_with = resolve_step["with"]
    assert resolve_with["test-files"] == "pytest"
    assert resolve_with["artifact-pattern"] == "pytest-results-py311"
    assert resolve_with["junit-pattern"] == "**/junit*.xml"
    assert 1 <= int(resolve_with["max-files"]) <= MAX_STAGED_FILES

    canary_idx = next(
        i for i, step in enumerate(steps) if "ci-esta-pytest canary-run" in str(step.get("run", ""))
    )
    canary_step = steps[canary_idx]
    assert f"steps.{resolve_id}.outputs.has-failures == 'true'" in str(canary_step.get("if", ""))
    canary_env = canary_step.get("env", {})
    assert canary_env.get("PREVIOUS_FAILURES_FILE") == f"${{{{ steps.{resolve_id}.outputs.failures-file }}}}"
    assert '"$PREVIOUS_FAILURES_FILE"' in canary_step["run"]
    assert "--junitxml=junit-canary.xml" in canary_step["run"]
    assert "&& rm -f junit-canary.xml" in canary_step["run"]
    assert canary_env.get("CI_REQUIRE_CARGO_NEXTEST") == "1"

    execute_idx = next(
        i for i, step in enumerate(steps) if "pytest-selective execute-plan" in str(step.get("run", ""))
    )
    assert "--junitxml=junit.xml" in steps[execute_idx]["run"]

    upload_idx = next(
        i
        for i, step in enumerate(steps)
        if str(step.get("uses", "")).startswith("actions/upload-artifact@")
        and step.get("with", {}).get("name") == "pytest-results-py311"
    )
    upload_step = steps[upload_idx]
    assert "!cancelled()" in str(upload_step.get("if", ""))
    assert "always()" not in str(upload_step.get("if", ""))
    assert "hashFiles('junit*.xml') != ''" in str(upload_step.get("if", ""))
    assert upload_step["with"]["path"] == "junit*.xml"
    assert upload_step["with"]["overwrite"] is True

    learn_idx = next(
        i for i, step in enumerate(steps) if step.get("uses") == "./actions/learn-test-timings"
    )
    assert steps[learn_idx]["with"]["junit-pattern"] == "junit.xml"
    assert steps[learn_idx]["with"]["artifact-name"] == "test-timings-py311"

    receipt_idx = next(
        i
        for i, step in enumerate(steps)
        if "fromJSON(needs.plan.outputs.receipts || '{}').tests" in str(step.get("name", ""))
    )
    assert resolve_idx < canary_idx < execute_idx < upload_idx < learn_idx < receipt_idx


def test_ci_quality_dogfoods_collect_ci_changes_and_lint_ci_code() -> None:
    """INVARIANT: quality checks out full history and lints changed workflows, actions, and CI shell scripts."""
    ci = _load("ci.yml")
    steps = ci["jobs"]["quality"]["steps"]

    checkout = next(step for step in steps if str(step.get("uses", "")).startswith("actions/checkout@"))
    assert checkout.get("with", {}).get("fetch-depth") == 0

    collect_idx = next(
        i for i, step in enumerate(steps) if step.get("uses") == "./actions/collect-ci-changes"
    )
    collect_step = steps[collect_idx]
    collect_id = collect_step["id"]
    ci_paths = [line.strip() for line in str(collect_step["with"]["ci-paths"]).splitlines() if line.strip()]
    assert ci_paths == [".github", "actions", "scripts/ci"]
    assert "github.event_name == 'pull_request'" in str(collect_step.get("if", ""))
    assert "github.event_name == 'push'" in str(collect_step.get("if", ""))

    lint_idx = next(i for i, step in enumerate(steps) if step.get("uses") == "./actions/lint-ci-code")
    lint_step = steps[lint_idx]
    lint_if = str(lint_step.get("if", ""))
    assert f"steps.{collect_id}.outputs.workflow-files != ''" in lint_if
    assert f"steps.{collect_id}.outputs.action-files != ''" in lint_if
    assert f"steps.{collect_id}.outputs.shell-files != ''" in lint_if
    lint_with = lint_step["with"]
    assert lint_with["action-files"] == f"${{{{ steps.{collect_id}.outputs.action-files }}}}"
    assert lint_with["workflow-files"] == f"${{{{ steps.{collect_id}.outputs.workflow-files }}}}"
    assert lint_with["shell-files"] == f"${{{{ steps.{collect_id}.outputs.shell-files }}}}"
    assert lint_with["base-sha"] == f"${{{{ steps.{collect_id}.outputs.base-sha }}}}"
    assert lint_with["head-sha"] == "${{ github.sha }}"
    assert collect_idx < lint_idx


@pytest.mark.parametrize(
    "workflow_name",
    [
        "ci.yml",
        "docs.yml",
        "dry-lint.yml",
        "dry-lint-judge.yml",
        "release.yml",
        "timing-history-example.yml",
    ],
)
def test_non_caller_jobs_have_timeout_minutes(workflow_name: str) -> None:
    """INVARIANT: Every runnable job in these workflows sets a positive integer timeout-minutes."""
    doc = _load(workflow_name)
    runnable = {job_id: job for job_id, job in doc["jobs"].items() if "uses" not in job}
    assert runnable, workflow_name
    for job_id, job in runnable.items():
        timeout = job.get("timeout-minutes")
        assert isinstance(timeout, int) and not isinstance(timeout, bool) and timeout > 0, (
            f"{workflow_name}:{job_id} missing positive integer timeout-minutes: {timeout!r}"
        )


def _repo_tree_entries(per_lane):
    """Build sorted TreeEntry items for all git-tracked files plus new worktree lane configs."""
    tracked = subprocess.check_output(
        ["git", "ls-files", "-z"], cwd=ROOT, text=False
    ).decode("utf-8").split("\0")
    entries = []
    seen = set()
    for rel in sorted(p for p in tracked if p):
        path = ROOT / rel
        if not path.exists():
            continue
        seen.add(rel)
        entries.append(per_lane.TreeEntry(path=rel, mode="100644", sha=f"orig:{rel}"))
    for extra in (".github/ci-lanes.json", ".github/public-actions-lanes.json"):
        if extra not in seen and (ROOT / extra).is_file():
            entries.append(per_lane.TreeEntry(path=extra, mode="100644", sha=f"orig:{extra}"))
    return sorted(entries, key=lambda item: item.path)


def _compute_workflow_identities(per_lane, config_rel: str, lane_keys: list[str], entries):
    config = per_lane.parse_lanes_config((ROOT / config_rel).read_text(encoding="utf-8"))
    global_patterns, plans, plan_failures = per_lane.resolve_lane_plans(
        lane_keys,
        planner_lane_keys={},
        explicit_global_paths=(),
        config=config,
        overrides=None,
    )
    assert plan_failures == {}, f"{config_rel}: unexpected plan failures {plan_failures}"
    identities, id_failures = per_lane.compute_lane_identities(
        entries, global_patterns=global_patterns, plans=plans
    )
    assert id_failures == {}, f"{config_rel}: unexpected identity failures {id_failures}"
    return identities


def test_ci_and_public_actions_dogfood_per_lane_lanes_config_and_receipts() -> None:
    """INVARIANT: Both ci.yml and public-actions.yml resolve per-lane receipts via lanes-config."""
    assert not (ROOT / ".github/validation-inputs.json").exists()

    ci = _load("ci.yml")
    plan = ci["jobs"]["plan"]
    assert plan["outputs"]["receipts"] == "${{ steps.evidence.outputs.receipts || '{}' }}"
    assert "receipt" not in plan["outputs"]
    assert not any(step.get("id") == "validation-inputs" for step in plan["steps"])
    ci_evidence = next(step for step in plan["steps"] if step.get("id") == "evidence")
    assert ci_evidence["with"]["lanes-config"] == ".github/ci-lanes.json"
    assert "input-paths" not in ci_evidence["with"]
    ci_lanes = json.loads(ci_evidence["with"]["lanes"])
    assert set(ci_lanes) == {"tests", "compat", "contracts", "quint"}
    for lane_key, job_id in (("tests", "tests"), ("compat", "compat"), ("contracts", "contracts"), ("quint", "quint")):
        last_step = ci["jobs"][job_id]["steps"][-1]
        assert (
            last_step["name"]
            == f"${{{{ fromJSON(needs.plan.outputs.receipts || '{{}}').{lane_key} || 'Uncached validation completed' }}}}"
        )

    pa = _load("public-actions.yml")
    select = pa["jobs"]["select-tests"]
    assert select["outputs"]["receipts"] == "${{ steps.evidence.outputs.receipts || '{}' }}"
    assert "receipt" not in select["outputs"]
    assert not any(step.get("id") == "validation-inputs" for step in select["steps"])
    pa_evidence = next(step for step in select["steps"] if step.get("id") == "evidence")
    assert pa_evidence["with"]["lanes-config"] == ".github/public-actions-lanes.json"
    assert "input-paths" not in pa_evidence["with"]
    pa_lanes = json.loads(pa_evidence["with"]["lanes"])
    assert set(pa_lanes) == {"bun", "linux", "windows", "mac", "typecheck", "public"}
    for lane_key, job_id in (("bun", "bun-cache"), ("typecheck", "cold-typecheck-scope"), ("public", "public-actions")):
        last_step = pa["jobs"][job_id]["steps"][-1]
        assert (
            last_step["name"]
            == f"${{{{ fromJSON(needs.select-tests.outputs.receipts || '{{}}').{lane_key} || 'Uncached validation completed' }}}}"
        )
    # Matrix job reporting-runtime emits the OS-specific lane receipt via guarded steps.
    runtime_steps = pa["jobs"]["reporting-runtime"]["steps"][-3:]
    for os_name, lane_key in (("ubuntu-latest", "linux"), ("windows-latest", "windows"), ("macos-latest", "mac")):
        matching = [
            step
            for step in runtime_steps
            if evaluate(step["if"], {"matrix": {"os": os_name}}) is True
        ]
        assert len(matching) == 1
        assert (
            matching[0]["name"]
            == f"${{{{ fromJSON(needs.select-tests.outputs.receipts || '{{}}').{lane_key} || 'Uncached validation completed' }}}}"
        )


@pytest.mark.parametrize(
    ("mutated_path", "expected_ci_changed", "expected_pa_changed"),
    [
        ("docs/evidence-reuse.md", set(), set()),
        ("documentation/index.md", set(), set()),
        ("LICENSE", set(), set()),
        ("CHANGELOG.md", set(), set()),
        ("actions/service-container/README.md", set(), set()),
        # README.md holds the pytest-quint-connect generated block; only quint reads it.
        ("README.md", {"quint"}, set()),
        # Quint model edits invalidate only quint.
        ("contracts/merged_pr/contract.qnt", {"quint"}, set()),
        # Soundness guards: files actually read by pytest suites MUST invalidate tests & compat.
        ("actions/README.md", {"tests", "compat"}, set()),
        ("actions/verify-release-lock/README.md", {"tests", "compat"}, set()),
        ("docs/python-api.md", {"tests", "compat"}, set()),
        ("docs/schemas/test-policy/policy.schema.json", {"tests", "compat"}, set()),
        ("docs/assets/board/sun-pass.svg", {"tests", "compat"}, set()),
        ("docs/benchmarks/2026-10-23-toolkit/ci-esta-39863205566.json", {"tests", "compat"}, set()),
        # Cross-lane isolation across tests, contracts, quint, and public-actions lanes.
        ("tests/test_cli.py", {"tests", "compat"}, set()),
        ("actions/setup-cached-bun/action.yml", {"tests", "compat"}, {"bun"}),
        ("actions/native-windows-git/use_native_windows_git.ps1", {"tests", "compat"}, {"windows"}),
        ("actions/typecheck-scope/scope.sh", {"tests", "compat"}, {"typecheck"}),
        ("release-please-config.json", set(), {"public"}),
    ],
)
def test_per_lane_inputs_isolate_docs_readme_and_unrelated_lanes(
    mutated_path: str,
    expected_ci_changed: set[str],
    expected_pa_changed: set[str],
) -> None:
    """INVARIANT: Docs/README edits never invalidate unrelated lanes, while real test inputs always invalidate."""
    per_lane = load_per_lane_inputs()
    entries = _repo_tree_entries(per_lane)
    ci_keys = ["tests", "compat", "contracts", "quint"]
    pa_keys = ["bun", "linux", "windows", "mac", "typecheck", "public"]

    ci_base = _compute_workflow_identities(per_lane, ".github/ci-lanes.json", ci_keys, entries)
    pa_base = _compute_workflow_identities(per_lane, ".github/public-actions-lanes.json", pa_keys, entries)

    mutated = [
        per_lane.TreeEntry(path=e.path, mode=e.mode, sha="mutated:deadbeef") if e.path == mutated_path else e
        for e in entries
    ]
    assert any(e.path == mutated_path for e in entries), f"{mutated_path} missing from repository tree"

    ci_after = _compute_workflow_identities(per_lane, ".github/ci-lanes.json", ci_keys, mutated)
    pa_after = _compute_workflow_identities(per_lane, ".github/public-actions-lanes.json", pa_keys, mutated)

    ci_changed = {k for k in ci_keys if ci_after[k] != ci_base[k]}
    pa_changed = {k for k in pa_keys if pa_after[k] != pa_base[k]}
    assert ci_changed == expected_ci_changed, f"{mutated_path}: ci changed {ci_changed} != {expected_ci_changed}"
    assert pa_changed == expected_pa_changed, f"{mutated_path}: pa changed {pa_changed} != {expected_pa_changed}"
