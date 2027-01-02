"""Tests for `ci-esta init` / `ci-esta add` scaffold generators (`ci_esta.scaffold`)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from ci_esta.adoption import inspect as inspect_adoption
from ci_esta.checkpoint import Checkpoint, workflow_document
from ci_esta.cli import main as cli_main
from ci_esta.scaffold import (
    DEFAULT_CHECKPOINT_CRON,
    OBSERVER_CONCURRENCY_GROUP,
    PR_EVIDENCE_MARKER,
    Feature,
    generate,
)


def _write(root: Path, rel: str, content: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


@pytest.mark.parametrize("sticky", [True, False])
def test_observer_parses_cleanly_and_has_zero_sticky_concurrency_warnings(tmp_path: Path, sticky: bool) -> None:
    """Critical invariant I1: generated observe-ci.yml parses with yaml.safe_load and passes adoption.py."""
    _write(
        tmp_path,
        ".github/workflows/ci.yml",
        """name: Main CI
on:
  pull_request:
  push:
    branches: [main]
concurrency:
  group: ci-${{ github.ref }}
  cancel-in-progress: true
jobs:
  tests:
    name: Unit tests
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - run: uv run pytest
  gate:
    name: Validation gate
    needs: [tests]
    if: always()
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - uses: gigaverse-app/ci-esta/actions/validation-gate@v1
""",
    )

    result = generate(Feature.OBSERVER, root=tmp_path, sticky=sticky)
    parsed = yaml.safe_load(result.content)
    assert isinstance(parsed, dict)

    # YAML 1.1 parses bare `on` as boolean True.
    events = parsed.get("on", parsed.get(True))
    assert events["workflow_run"]["workflows"] == ["Main CI"]
    assert events["workflow_run"]["types"] == ["requested", "completed"]

    expected_perm = "write" if sticky else "read"
    assert parsed["permissions"]["pull-requests"] == expected_perm

    jobs = parsed["jobs"]
    assert "report" in jobs
    assert ("report-start" in jobs) is sticky

    expected_concurrency = {"group": OBSERVER_CONCURRENCY_GROUP, "cancel-in-progress": False}
    for job_id, job in jobs.items():
        assert job["concurrency"] == expected_concurrency, job_id
        assert job["timeout-minutes"] == 5
        obs_steps = [step for step in job["steps"] if "actions/ci-observability@v1" in step.get("uses", "")]
        assert len(obs_steps) == 1
        inputs = obs_steps[0]["with"]
        assert "pull-request-number" in inputs
        assert inputs["post-sticky"] == ("true" if sticky else "false")
        assert json.loads(inputs["required-gates-json"]) == [
            {"kind": "actions_job", "job_name": "Validation gate"}
        ]

    # Write observer into the repo and verify adoption.py emits zero sticky-concurrency, sticky-permissions, or reporting warnings.
    _write(tmp_path, ".github/workflows/observe-ci.yml", result.content)
    adoption = inspect_adoption(tmp_path)
    suggestion_ids = {item.id for item in adoption.suggestions}
    assert "sticky-concurrency" not in suggestion_ids
    assert "sticky-permissions" not in suggestion_ids
    assert "reporting" not in suggestion_ids
    assert "no-time-limit" not in suggestion_ids
    assert "no-cancel-rule" not in suggestion_ids
    assert "head_branch" in OBSERVER_CONCURRENCY_GROUP
    if sticky:
        assert "workflow_run.event == 'pull_request'" in jobs["report-start"]["if"]


def test_observer_explicit_overrides_and_special_characters_are_yaml_safe(tmp_path: Path) -> None:
    result = generate(
        Feature.OBSERVER,
        root=tmp_path,
        workflow_name="CI: Build & Test",
        gate="Gate: 'All' Checks",
        sticky=True,
    )
    parsed = yaml.safe_load(result.content)
    events = parsed.get("on", parsed.get(True))
    assert events["workflow_run"]["workflows"] == ["CI: Build & Test"]
    gates = json.loads(parsed["jobs"]["report"]["steps"][0]["with"]["required-gates-json"])
    assert gates == [{"kind": "actions_job", "job_name": "Gate: 'All' Checks"}]


def test_observer_auto_detects_single_job_and_handles_empty_repo(tmp_path: Path) -> None:
    empty_result = generate(Feature.OBSERVER, root=tmp_path)
    empty_parsed = yaml.safe_load(empty_result.content)
    assert empty_parsed.get("on", empty_parsed.get(True))["workflow_run"]["workflows"] == ["CI"]
    assert json.loads(empty_parsed["jobs"]["report"]["steps"][0]["with"]["required-gates-json"]) == []
    assert empty_result.notes

    _write(
        tmp_path,
        ".github/workflows/test.yml",
        """name: Tests
on: [pull_request]
jobs:
  check:
    name: Pytest suite
    runs-on: ubuntu-latest
    steps:
      - run: pytest
""",
    )
    detected = generate(Feature.OBSERVER, root=tmp_path)
    parsed = yaml.safe_load(detected.content)
    assert parsed.get("on", parsed.get(True))["workflow_run"]["workflows"] == ["Tests"]
    assert json.loads(parsed["jobs"]["report"]["steps"][0]["with"]["required-gates-json"]) == [
        {"kind": "actions_job", "job_name": "Pytest suite"}
    ]


def test_evidence_reuse_snippet_is_yaml_quoted_and_passes_adoption_checks(tmp_path: Path) -> None:
    """Critical invariant I2: PR evidence marker is double-quoted so YAML never truncates at `#`."""
    _write(
        tmp_path,
        ".github/workflows/ci.yml",
        """name: CI
on: [pull_request, push]
jobs:
  backend:
    name: Backend tests
    runs-on: ubuntu-latest
    steps:
      - run: pytest
""",
    )
    result = generate(Feature.EVIDENCE_REUSE, root=tmp_path)
    assert f'name: "{PR_EVIDENCE_MARKER}"' in result.content

    parsed = yaml.safe_load(result.content)
    assert parsed["permissions"] == {
        "actions": "read",
        "checks": "read",
        "contents": "read",
        "pull-requests": "read",
    }
    plan_steps = parsed["jobs"]["plan"]["steps"]
    marker_steps = [step for step in plan_steps if step.get("name") == PR_EVIDENCE_MARKER]
    assert len(marker_steps) == 1
    resolve_step = next(step for step in plan_steps if "resolve-lane-evidence@v1" in step.get("uses", ""))
    assert json.loads(resolve_step["with"]["lanes"]) == {"backend": "Backend tests"}
    assert resolve_step["with"]["reuse-after-merge"] == "true"

    # Assemble into a full workflow and confirm adoption.py accepts receipt, lanes, and ownership marker.
    full_workflow = "name: CI\non: [pull_request, push]\n" + result.content
    _write(tmp_path, ".github/workflows/ci.yml", full_workflow)
    adoption = inspect_adoption(tmp_path)
    suggestion_ids = {item.id for item in adoption.suggestions}
    assert "reuse-receipt" not in suggestion_ids
    assert "reuse-no-lanes" not in suggestion_ids
    assert "reuse-ownership-marker" not in suggestion_ids
    assert "reuse-after-merge-permissions" not in suggestion_ids
    assert "resolve-lane-evidence-permissions" not in suggestion_ids


def test_evidence_reuse_snippet_defaults_to_per_lane_lanes_config_and_receipts(tmp_path: Path) -> None:
    """Multi-lane scaffold emits per-lane lanes-config + plural receipts and triggers zero lane-scoping warnings."""
    _write(
        tmp_path,
        ".github/workflows/ci.yml",
        """name: CI
on: [pull_request, push]
jobs:
  backend:
    name: Backend tests
    runs-on: ubuntu-latest
    steps:
      - run: pytest
  frontend:
    name: Frontend tests
    runs-on: ubuntu-latest
    steps:
      - run: bun test
""",
    )
    result = generate(Feature.EVIDENCE_REUSE, root=tmp_path)
    assert "ci-esta replay" in result.content
    assert result.notes and "ci-esta replay" in result.notes[0]

    parsed = yaml.safe_load(result.content)
    assert parsed["jobs"]["plan"]["outputs"]["receipts"] == "${{ steps.evidence.outputs.receipts || '{}' }}"
    resolve_step = next(
        step for step in parsed["jobs"]["plan"]["steps"] if "resolve-lane-evidence@v1" in step.get("uses", "")
    )
    assert resolve_step["with"]["lanes-config"] == ".github/ci-lanes.json"
    assert "input-paths" not in resolve_step["with"]
    assert json.loads(resolve_step["with"]["lanes"]) == {
        "backend": "Backend tests",
        "frontend": "Frontend tests",
    }

    for lane_key in ("backend", "frontend"):
        assert lane_key in parsed["jobs"]
        receipt_step = parsed["jobs"][lane_key]["steps"][-1]
        assert f"fromJSON(needs.plan.outputs.receipts || '{{}}').{lane_key}" in receipt_step["name"]

    # Assemble into a full workflow with the matching narrow .github/ci-lanes.json and confirm zero warnings.
    _write(
        tmp_path,
        ".github/ci-lanes.json",
        json.dumps(
            {
                "global_inputs": [".github/ci-lanes.json", ".github/workflows/ci.yml"],
                "lanes": {
                    "backend": {"inputs": ["backend/**"]},
                    "frontend": {"inputs": ["frontend/**"]},
                },
            }
        ),
    )
    full_workflow = "name: CI\non: [pull_request, push]\n" + result.content
    _write(tmp_path, ".github/workflows/ci.yml", full_workflow)
    adoption = inspect_adoption(tmp_path)
    suggestion_ids = {item.id for item in adoption.suggestions}
    assert not {
        "reuse-receipt",
        "per-lane-receipt-mismatch",
        "coarse-lane-inputs",
        "overbroad-global-inputs",
        "reuse-no-lanes",
        "reuse-ownership-marker",
        "reuse-after-merge-permissions",
        "resolve-lane-evidence-permissions",
    } & suggestion_ids


def test_evidence_reuse_quotes_yaml_special_job_names_and_rejects_invalid_lane_keys(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    result = generate(Feature.EVIDENCE_REUSE, root=tmp_path, lanes={"api_tests": "yes"})
    parsed = yaml.safe_load(result.content)
    assert parsed["jobs"]["api_tests"]["name"] == "yes"

    assert cli_main(["add", "evidence-reuse", "--lanes", '{"bad key": "Tests"}']) == 2
    assert "valid job IDs" in capsys.readouterr().err


def test_lint_ci_code_and_measure_runner_cpu_snippets_parse_cleanly(tmp_path: Path) -> None:
    lint_result = generate(Feature.LINT_CI_CODE, root=tmp_path)
    lint_parsed = yaml.safe_load(lint_result.content)
    steps = lint_parsed["jobs"]["lint-ci-code"]["steps"]
    uses_list = [step.get("uses", "") for step in steps]
    assert "gigaverse-app/ci-esta/actions/collect-ci-changes@v1" in uses_list
    assert "gigaverse-app/ci-esta/actions/lint-ci-code@v1" in uses_list
    lint_step = next(step for step in steps if "lint-ci-code@v1" in step.get("uses", ""))
    assert lint_step["with"]["head-sha"] == "${{ github.sha }}"
    assert lint_step["with"]["workflow-files"] == "${{ steps.ci-changes.outputs.workflow-files }}"

    cpu_result = generate(Feature.MEASURE_RUNNER_CPU, root=tmp_path)
    cpu_parsed = yaml.safe_load(cpu_result.content)
    assert cpu_parsed["steps"] == [
        {"name": "Measure runner CPU", "uses": "gigaverse-app/ci-esta/actions/measure-runner-cpu@v1"}
    ]


def test_weekly_checkpoint_delegates_directly_to_checkpoint_module(tmp_path: Path) -> None:
    """Invariant I4: weekly-checkpoint matches checkpoint.workflow_document() with zero duplication."""
    _write(tmp_path, ".github/workflows/ci.yml", "name: CI\non: [pull_request]\njobs: {}\n")
    result = generate(Feature.WEEKLY_CHECKPOINT, root=tmp_path, cron="0 4 * * 0", ref="main")
    expected = workflow_document(Checkpoint(workflows=["ci.yml"], ref="main"), "0 4 * * 0")
    assert yaml.safe_load(result.content) == expected
    assert result.default_path == ".github/workflows/weekly-checkpoint.yml"

    default_result = generate(Feature.WEEKLY_CHECKPOINT, root=tmp_path)
    assert yaml.safe_load(default_result.content) == workflow_document(
        Checkpoint(workflows=["ci.yml"]), DEFAULT_CHECKPOINT_CRON
    )


def test_cli_init_and_add_stdout_default_write_and_overwrite_protection(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Invariant I3: default prints to stdout; --write creates file; existing file requires --force."""
    # Default prints to stdout without touching disk.
    assert cli_main(["init", "observer", "--root", str(tmp_path)]) == 0
    stdout = capsys.readouterr().out
    assert "workflow_run:" in stdout
    observer_path = tmp_path / ".github/workflows/observe-ci.yml"
    assert not observer_path.exists()

    # --write writes the default file.
    assert cli_main(["init", "observer", "--root", str(tmp_path), "--write"]) == 0
    capsys.readouterr()
    assert observer_path.is_file()
    original = observer_path.read_text(encoding="utf-8")

    # Refuses to overwrite without --force.
    assert cli_main(["init", "observer", "--root", str(tmp_path), "--no-sticky", "--write"]) == 2
    err = capsys.readouterr().err
    assert "--force" in err
    assert observer_path.read_text(encoding="utf-8") == original

    # Overwrites when --force is passed.
    assert cli_main(["init", "observer", "--root", str(tmp_path), "--no-sticky", "--write", "--force"]) == 0
    capsys.readouterr()
    updated = yaml.safe_load(observer_path.read_text(encoding="utf-8"))
    assert updated["permissions"]["pull-requests"] == "read"
    assert "report-start" not in updated["jobs"]

    # --dry-run overrides --write.
    custom_out = tmp_path / "custom.yml"
    assert cli_main(["add", "measure-runner-cpu", "--output", str(custom_out), "--dry-run"]) == 0
    assert not custom_out.exists()
    assert "measure-runner-cpu@v1" in capsys.readouterr().out

    # Snippet-only feature refuses --write without --output.
    assert cli_main(["add", "evidence-reuse", "--root", str(tmp_path), "--write"]) == 2
    assert "--output" in capsys.readouterr().err

    # Explicit --output works for snippets too.
    assert cli_main(["add", "evidence-reuse", "--root", str(tmp_path), "--output", str(custom_out)]) == 0
    capsys.readouterr()
    assert PR_EVIDENCE_MARKER in custom_out.read_text(encoding="utf-8")
