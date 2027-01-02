"""Contract tests pinning CI-esta's self-dogfooding in its own workflows."""

# gv:test-dependency: .github/workflows/ci.yml
# gv:test-dependency: .github/workflows/docs.yml
# gv:test-dependency: .github/workflows/dry-lint.yml
# gv:test-dependency: .github/workflows/dry-lint-judge.yml
# gv:test-dependency: .github/workflows/release.yml
# gv:test-dependency: .github/workflows/timing-history-example.yml

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from ci_esta.testing.canary_run import MAX_STAGED_FILES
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
        i for i, step in enumerate(steps) if "needs.plan.outputs.receipt" in str(step.get("name", ""))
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
