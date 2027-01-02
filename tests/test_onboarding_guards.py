"""Regression tests for CI-esta onboarding guards and checkpoint CLI ergonomics."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from ci_esta.adoption import inspect as inspect_adoption
from ci_esta.checkpoint import main as checkpoint_main
from ci_esta.cli import main as cli_main
from ci_esta.testing.workflow_adoption import check


def _write(root: Path, rel_path: str, content: str) -> Path:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


# ---------------------------------------------------------------------------
# 1. reuse-after-merge: 'true' permission check (adoption + check-workflow)
# ---------------------------------------------------------------------------


def _reuse_after_merge_workflow(
    *,
    workflow_permissions: object = "OMIT",
    job_permissions: object = "OMIT",
    reuse_after_merge: object = "true",
    allow_reuse: object = "OMIT",
    uses: str = "gigaverse-app/ci-esta/actions/resolve-lane-evidence@v1",
) -> dict:
    evidence_with: dict = {
        "lanes": '{"tests":"Tests"}',
        "input-paths": '["src","tests"]',
        "reuse-after-merge": reuse_after_merge,
    }
    if allow_reuse != "OMIT":
        evidence_with["allow-reuse"] = allow_reuse
    plan_job: dict = {
        "runs-on": "ubuntu-latest",
        "outputs": {"receipt": "${{ steps.evidence.outputs.receipt }}"},
        "steps": [
            {
                "name": "PR evidence #${{ github.event.pull_request.number }} head ${{ github.event.pull_request.head.sha }}",
                "if": "github.event_name == 'pull_request'",
                "run": "true",
            },
            {
                "id": "evidence",
                "uses": uses,
                "with": evidence_with,
            },
        ],
    }
    if job_permissions != "OMIT":
        plan_job["permissions"] = job_permissions
    doc: dict = {
        "name": "CI",
        "on": ["pull_request", "push"],
        "jobs": {
            "plan": plan_job,
            "tests": {
                "name": "Tests",
                "needs": "plan",
                "runs-on": "ubuntu-latest",
                "steps": [
                    {"run": "pytest -q"},
                    {
                        "name": "${{ needs.plan.outputs.receipt || 'No execution receipt' }}",
                        "if": "${{ needs.plan.outputs.receipt != '' }}",
                        "run": "true",
                    },
                ],
            },
            "gate": {
                "name": "Validation gate",
                "needs": ["plan", "tests"],
                "if": "${{ !cancelled() }}",
                "runs-on": "ubuntu-latest",
                "steps": [
                    {
                        "uses": "gigaverse-app/ci-esta/actions/validation-gate@v1",
                        "with": {"needs": "${{ toJSON(needs) }}"},
                    }
                ],
            },
        },
    }
    if workflow_permissions != "OMIT":
        doc["permissions"] = workflow_permissions
    return doc


@pytest.mark.parametrize(
    ("workflow_permissions", "job_permissions", "expected_missing"),
    [
        # Shared example: job-level explicit permissions missing pull-requests (403 on commits/{sha}/pulls)
        ("OMIT", {"actions": "read", "checks": "read", "contents": "read"}, ["pull-requests: read"]),
        # Workflow-level explicit permissions missing checks: read (403 on checks.listForRef)
        ({"actions": "read", "contents": "read", "pull-requests": "read"}, "OMIT", ["checks: read"]),
        # Workflow-level explicit permissions missing pull-requests
        ({"actions": "read", "checks": "read", "contents": "read"}, "OMIT", ["pull-requests: read"]),
        # Workflow-level explicit permissions missing actions
        ({"checks": "read", "pull-requests": "read", "contents": "read"}, "OMIT", ["actions: read"]),
        # Job-level permissions completely replace workflow-level permissions
        (
            {"actions": "read", "checks": "read", "pull-requests": "read"},
            {"actions": "read", "checks": "read", "contents": "read"},
            ["pull-requests: read"],
        ),
        (
            {"actions": "read", "checks": "read", "pull-requests": "read"},
            {"actions": "read", "contents": "read", "pull-requests": "read"},
            ["checks: read"],
        ),
        # Workflow permissions: {} denies all scopes
        ({}, "OMIT", ["actions: read", "checks: read", "pull-requests: read"]),
        # Job permissions: {} overrides workflow read-all
        ("read-all", {}, ["actions: read", "checks: read", "pull-requests: read"]),
        # Explicit 'none' does not satisfy read
        ("OMIT", {"actions": "read", "checks": "read", "pull-requests": "none"}, ["pull-requests: read"]),
        ("OMIT", {"actions": "read", "checks": "none", "pull-requests": "read"}, ["checks: read"]),
    ],
)
def test_reuse_after_merge_flags_missing_explicit_permissions(
    tmp_path: Path,
    workflow_permissions: object,
    job_permissions: object,
    expected_missing: list[str],
) -> None:
    """INVARIANT: reuse-after-merge: 'true' with explicit permissions omitting actions/checks/pull-requests is flagged."""
    doc = _reuse_after_merge_workflow(
        workflow_permissions=workflow_permissions,
        job_permissions=job_permissions,
    )
    workflow = _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(doc, sort_keys=False))

    report = inspect_adoption(tmp_path)
    matches = [item for item in report.suggestions if item.id == "reuse-after-merge-permissions"]
    assert len(matches) == 1
    assert matches[0].evidence == [".github/workflows/ci.yml"]
    for scope in expected_missing:
        assert scope in matches[0].advice

    with pytest.raises(ValueError, match="resolve-lane-evidence is missing required permissions"):
        check(workflow, None, tmp_path)


@pytest.mark.parametrize(
    ("workflow_permissions", "job_permissions", "expected_missing"),
    [
        # PR-only resolve-lane-evidence omitting checks: read
        ({"actions": "read", "contents": "read"}, "OMIT", ["checks: read"]),
        # PR-only resolve-lane-evidence omitting actions: read and checks: read
        ({"contents": "read"}, "OMIT", ["actions: read", "checks: read"]),
        # Job-level permissions override drops checks: read
        ({"actions": "read", "checks": "read"}, {"actions": "read", "contents": "read"}, ["checks: read"]),
    ],
)
def test_resolve_lane_evidence_without_after_merge_flags_missing_actions_or_checks_read(
    tmp_path: Path,
    workflow_permissions: object,
    job_permissions: object,
    expected_missing: list[str],
) -> None:
    """INVARIANT: any active resolve-lane-evidence job with explicit permissions needs actions: read and checks: read."""
    doc = _reuse_after_merge_workflow(
        workflow_permissions=workflow_permissions,
        job_permissions=job_permissions,
        reuse_after_merge="false",
    )
    workflow = _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(doc, sort_keys=False))

    report = inspect_adoption(tmp_path)
    matches = [item for item in report.suggestions if item.id == "resolve-lane-evidence-permissions"]
    assert len(matches) == 1
    assert "pull-requests: read" not in matches[0].advice
    for scope in expected_missing:
        assert scope in matches[0].advice

    with pytest.raises(ValueError, match="resolve-lane-evidence is missing required permissions"):
        check(workflow, None, tmp_path)


@pytest.mark.parametrize(
    ("workflow_permissions", "job_permissions", "reuse_after_merge", "allow_reuse"),
    [
        # Control: job-level grants all three
        ("OMIT", {"actions": "read", "checks": "read", "contents": "read", "pull-requests": "read"}, "true", "OMIT"),
        # Control: workflow-level grants all three with no job override
        ({"actions": "read", "checks": "read", "pull-requests": "read"}, "OMIT", "true", "OMIT"),
        # Control: write satisfies read
        ("OMIT", {"actions": "write", "checks": "write", "pull-requests": "write"}, "true", "OMIT"),
        # Control: job-level grants all three even when workflow has permissions: {}
        ({}, {"actions": "read", "checks": "read", "pull-requests": "read"}, "true", "OMIT"),
        # Control: read-all and write-all satisfy all scopes
        ("read-all", "OMIT", "true", "OMIT"),
        ("write-all", "OMIT", "true", "OMIT"),
        # Control: both omitted -> default GitHub token permissions apply
        ("OMIT", "OMIT", "true", "OMIT"),
        # Control: reuse-after-merge disabled needs actions+checks, not pull-requests
        ({"actions": "read", "checks": "read", "contents": "read"}, "OMIT", "false", "OMIT"),
        # Control: allow-reuse: 'false' makes zero API calls so restricted permissions are fine
        ({"contents": "read"}, "OMIT", "false", "false"),
    ],
)
def test_reuse_after_merge_accepts_valid_or_default_permissions(
    tmp_path: Path,
    workflow_permissions: object,
    job_permissions: object,
    reuse_after_merge: object,
    allow_reuse: object,
) -> None:
    doc = _reuse_after_merge_workflow(
        workflow_permissions=workflow_permissions,
        job_permissions=job_permissions,
        reuse_after_merge=reuse_after_merge,
        allow_reuse=allow_reuse,
    )
    workflow = _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(doc, sort_keys=False))

    report = inspect_adoption(tmp_path)
    suggestion_ids = {item.id for item in report.suggestions}
    assert "reuse-after-merge-permissions" not in suggestion_ids
    assert "resolve-lane-evidence-permissions" not in suggestion_ids
    assert "every job reaches the gate" in check(workflow, None, tmp_path)


def test_reuse_after_merge_boolean_true_is_also_checked(tmp_path: Path) -> None:
    doc = _reuse_after_merge_workflow(
        job_permissions={"actions": "read", "checks": "read", "contents": "read"},
        reuse_after_merge=True,
    )
    workflow = _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(doc, sort_keys=False))

    assert "reuse-after-merge-permissions" in {item.id for item in inspect_adoption(tmp_path).suggestions}
    with pytest.raises(ValueError, match="missing: pull-requests: read"):
        check(workflow, None, tmp_path)


def test_reuse_after_merge_flags_only_offending_job_when_multiple_jobs_call_action(tmp_path: Path) -> None:
    doc = _reuse_after_merge_workflow(
        workflow_permissions={"actions": "read", "checks": "read", "pull-requests": "read"},
        job_permissions="OMIT",
    )
    doc["jobs"]["bad-plan"] = {
        "runs-on": "ubuntu-latest",
        "permissions": {"actions": "read", "checks": "read", "contents": "read"},
        "steps": [
            {
                "uses": "gigaverse-app/ci-esta/actions/resolve-lane-evidence@v1",
                "with": {"lanes": '{"tests":"Tests"}', "reuse-after-merge": "true"},
            }
        ],
    }
    doc["jobs"]["gate"]["needs"].append("bad-plan")
    workflow = _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(doc, sort_keys=False))

    matches = [item for item in inspect_adoption(tmp_path).suggestions if item.id == "reuse-after-merge-permissions"]
    assert len(matches) == 1
    assert "job 'bad-plan'" in matches[0].advice
    assert "job 'plan'" not in matches[0].advice

    with pytest.raises(ValueError, match=r"bad-plan \(missing: pull-requests: read\)"):
        check(workflow, None, tmp_path)


def test_reuse_version_only_release_names_actual_flag_when_permissions_missing(tmp_path: Path) -> None:
    doc = _reuse_after_merge_workflow(
        workflow_permissions={"actions": "read", "checks": "read", "contents": "read"},
        reuse_after_merge="false",
    )
    doc["jobs"]["plan"]["steps"][1]["with"]["reuse-version-only-release"] = "true"
    workflow = _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(doc, sort_keys=False))

    matches = [item for item in inspect_adoption(tmp_path).suggestions if item.id == "reuse-after-merge-permissions"]
    assert len(matches) == 1
    assert "`reuse-version-only-release: 'true'`" in matches[0].advice
    assert "`reuse-after-merge: 'true'`" not in matches[0].advice
    assert "pull-requests: read" in matches[0].advice

    with pytest.raises(ValueError, match=r"plan \(missing: pull-requests: read\)"):
        check(workflow, None, tmp_path)


# ---------------------------------------------------------------------------
# 2. check-workflow exempts reporting-only ci-observability jobs
# ---------------------------------------------------------------------------


def _lane_workflow_with_extra_jobs(extra_jobs: dict[str, dict], *, gate_needs_extra: tuple[str, ...] = ()) -> dict:
    return {
        "on": ["pull_request", "push"],
        "jobs": {
            "select-tests": {"runs-on": "ubuntu-latest", "steps": [{"run": "echo plan"}]},
            "unit": {
                "needs": "select-tests",
                "if": "fromJSON(needs.select-tests.outputs.lanes).unit",
                "runs-on": "ubuntu-latest",
                "steps": [{"run": "pytest -q"}],
            },
            "gate": {
                "name": "Validation gate",
                "needs": ["select-tests", "unit", *gate_needs_extra],
                "if": "${{ !cancelled() }}",
                "runs-on": "ubuntu-latest",
                "steps": [
                    {
                        "uses": "gigaverse-app/ci-esta/actions/validation-gate@v1",
                        "with": {
                            "needs": "${{ toJSON(needs) }}",
                            "lanes": "${{ needs.select-tests.outputs.lanes || '{}' }}",
                            "lane-jobs": '{"unit":["unit"]}',
                        },
                    }
                ],
            },
            **extra_jobs,
        },
    }


def test_check_workflow_exempts_reporting_only_ci_observability_jobs(tmp_path: Path) -> None:
    """INVARIANT: staged reporting-only ci-observability jobs outside the gate pass check-workflow."""
    reporting_jobs = {
        "report-start": {
            "if": "github.event_name == 'pull_request'",
            "runs-on": "ubuntu-latest",
            "steps": [
                {"uses": "actions/checkout@v7", "with": {"persist-credentials": False}},
                {
                    "uses": "gigaverse-app/ci-esta/actions/ci-observability@v1",
                    "with": {"sticky-phase": "start"},
                },
            ],
        },
        "report-plan": {
            "needs": "select-tests",
            "if": "github.event_name == 'pull_request'",
            "runs-on": "ubuntu-latest",
            "steps": [
                {"uses": "./actions/ci-observability", "with": {"sticky-phase": "plan"}},
                {"uses": "actions/upload-artifact@v7", "with": {"name": "plan-report", "path": "ci-observability.json"}},
            ],
        },
    }
    lane_file = _write(tmp_path, "lanes.json", json.dumps({"lanes": {"unit": {}}}))
    workflow = _write(
        tmp_path,
        ".github/workflows/ci.yml",
        yaml.safe_dump(_lane_workflow_with_extra_jobs(reporting_jobs), sort_keys=False),
    )
    assert "contracts passed" in check(workflow, lane_file, tmp_path)

    # Also passes in a plain-gate workflow without lanes.
    plain = {
        "on": "pull_request",
        "jobs": {
            "tests": {"runs-on": "ubuntu-latest", "steps": [{"run": "pytest -q"}]},
            "gate": {
                "name": "Validation gate",
                "needs": ["tests"],
                "if": "${{ !cancelled() }}",
                "runs-on": "ubuntu-latest",
                "steps": [
                    {
                        "uses": "gigaverse-app/ci-esta/actions/validation-gate@v1",
                        "with": {"needs": "${{ toJSON(needs) }}"},
                    }
                ],
            },
            "report-start": reporting_jobs["report-start"],
        },
    }
    plain_wf = _write(tmp_path, ".github/workflows/plain.yml", yaml.safe_dump(plain, sort_keys=False))
    assert "every job reaches the gate" in check(plain_wf, None, tmp_path)


@pytest.mark.parametrize(
    ("job_id", "job_spec"),
    [
        ("lint", {"runs-on": "ubuntu-latest", "steps": [{"run": "ruff check ."}]}),
        (
            "report-with-run",
            {
                "runs-on": "ubuntu-latest",
                "steps": [
                    {"uses": "gigaverse-app/ci-esta/actions/ci-observability@v1"},
                    {"run": "echo extra work"},
                ],
            },
        ),
        (
            "report-with-other-action",
            {
                "runs-on": "ubuntu-latest",
                "steps": [
                    {"uses": "actions/setup-python@v5"},
                    {"uses": "gigaverse-app/ci-esta/actions/ci-observability@v1"},
                ],
            },
        ),
        (
            "checkout-only",
            {
                "runs-on": "ubuntu-latest",
                "steps": [{"uses": "actions/checkout@v7"}],
            },
        ),
        (
            "enrichment-not-observability",
            {
                "runs-on": "ubuntu-latest",
                "steps": [{"uses": "gigaverse-app/ci-esta/actions/ci-observability-enrichment@v1"}],
            },
        ),
    ],
)
def test_check_workflow_still_rejects_non_reporting_jobs_outside_gate(
    tmp_path: Path,
    job_id: str,
    job_spec: dict,
) -> None:
    """Control: any non-reporting job outside the gate still fails _check_every_job_reaches."""
    lane_file = _write(tmp_path, "lanes.json", json.dumps({"lanes": {"unit": {}}}))
    workflow = _write(
        tmp_path,
        ".github/workflows/ci.yml",
        yaml.safe_dump(_lane_workflow_with_extra_jobs({job_id: job_spec}), sort_keys=False),
    )
    with pytest.raises(ValueError, match=rf"outside the aggregate gate: \['{job_id}'\]"):
        check(workflow, lane_file, tmp_path)


def test_conditional_reporting_job_inside_gate_needs_still_fails_unmapped_skip_check(tmp_path: Path) -> None:
    """Control: if a conditional reporting job is wired into gate.needs, its skip condition still fails."""
    report_job = {
        "if": "github.event_name == 'pull_request'",
        "runs-on": "ubuntu-latest",
        "steps": [{"uses": "gigaverse-app/ci-esta/actions/ci-observability@v1"}],
    }
    lane_file = _write(tmp_path, "lanes.json", json.dumps({"lanes": {"unit": {}}}))
    workflow = _write(
        tmp_path,
        ".github/workflows/ci.yml",
        yaml.safe_dump(
            _lane_workflow_with_extra_jobs({"report-start": report_job}, gate_needs_extra=("report-start",)),
            sort_keys=False,
        ),
    )
    with pytest.raises(ValueError, match="conditions can skip them, which fails the gate: report-start"):
        check(workflow, lane_file, tmp_path)


# ---------------------------------------------------------------------------
# 3. YAML '#' comment trap in reuse-ownership-marker
# ---------------------------------------------------------------------------


def test_reuse_ownership_marker_diagnostic_shows_yaml_quoted_step_name(tmp_path: Path) -> None:
    """Unquoted `#` is parsed by YAML as a comment; the diagnostic must show the YAML-quoted form."""
    _write(
        tmp_path,
        ".github/workflows/ci.yml",
        """
on: [pull_request, push]
jobs:
  plan:
    outputs:
      receipt: ${{ steps.evidence.outputs.receipt }}
    steps:
      - name: PR evidence #${{ github.event.pull_request.number }} head ${{ github.event.pull_request.head.sha }}
        if: github.event_name == 'pull_request'
        run: 'true'
      - id: evidence
        uses: gigaverse-app/ci-esta/actions/resolve-lane-evidence@v1
        with:
          lanes: '{"tests":"Tests"}'
          reuse-after-merge: 'true'
  tests:
    name: Tests
    needs: plan
    steps:
      - run: pytest -q
      - name: ${{ needs.plan.outputs.receipt || 'No execution receipt' }}
        run: 'true'
""",
    )
    report = inspect_adoption(tmp_path)
    (finding,) = [item for item in report.suggestions if item.id == "reuse-ownership-marker"]
    expected = 'name: "PR evidence #${{ github.event.pull_request.number }} head ${{ github.event.pull_request.head.sha }}"'
    assert expected in finding.advice
    assert "comment" in finding.advice.lower()


# ---------------------------------------------------------------------------
# 4. Sticky PR reporter permissions & plural outputs.receipts compatibility
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("post_sticky_line", ["", "          post-sticky: 'true'\n", "          post-sticky: true\n"])
def test_sticky_observer_missing_write_permission_is_flagged(tmp_path: Path, post_sticky_line: str) -> None:
    """INVARIANT: ci-observability defaults post-sticky to 'true' and requires pull-requests: write."""
    _write(
        tmp_path,
        ".github/workflows/observe-ci.yml",
        f"""
name: CI report
on:
  workflow_run:
    workflows: [CI]
    types: [completed]
permissions:
  contents: read
  actions: read
  pull-requests: read
jobs:
  report:
    runs-on: ubuntu-latest
    steps:
      - uses: gigaverse-app/ci-esta/actions/ci-observability@v1
        with:
          github-token: ${{{{ github.token }}}}
          run-id: ${{{{ github.event.workflow_run.id }}}}
{post_sticky_line}""",
    )
    report = inspect_adoption(tmp_path)
    (finding,) = [item for item in report.suggestions if item.id == "sticky-permissions"]
    assert finding.evidence == [".github/workflows/observe-ci.yml"]
    assert "pull-requests: write" in finding.advice


def test_sticky_observer_with_write_permission_or_disabled_passes(tmp_path: Path) -> None:
    _write(
        tmp_path,
        ".github/workflows/observe-ok.yml",
        """
name: CI report
on:
  workflow_run:
    workflows: [CI]
    types: [completed]
permissions:
  contents: read
  actions: read
  pull-requests: write
jobs:
  report:
    runs-on: ubuntu-latest
    steps:
      - uses: gigaverse-app/ci-esta/actions/ci-observability@v1
        with:
          github-token: ${{ github.token }}
          run-id: ${{ github.event.workflow_run.id }}
""",
    )
    _write(
        tmp_path,
        ".github/workflows/observe-off.yml",
        """
name: CI report off
on:
  workflow_run:
    workflows: [CI]
    types: [completed]
permissions:
  contents: read
  actions: read
  pull-requests: read
jobs:
  report:
    runs-on: ubuntu-latest
    steps:
      - uses: gigaverse-app/ci-esta/actions/ci-observability@v1
        with:
          github-token: ${{ github.token }}
          run-id: ${{ github.event.workflow_run.id }}
          post-sticky: 'false'
""",
    )
    _write(
        tmp_path,
        ".github/workflows/report-default-off.yml",
        """
name: Reusable report default off
on:
  workflow_run:
    workflows: [CI]
    types: [completed]
permissions:
  contents: read
  actions: read
  pull-requests: read
jobs:
  report:
    uses: gigaverse-app/ci-esta/.github/workflows/report.yml@v1
    with:
      run-id: ${{ github.event.workflow_run.id }}
""",
    )
    report = inspect_adoption(tmp_path)
    assert "sticky-permissions" not in {item.id for item in report.suggestions}


def test_reusable_report_post_sticky_true_without_write_permission_is_flagged(tmp_path: Path) -> None:
    _write(
        tmp_path,
        ".github/workflows/observe-ci.yml",
        """
name: CI report
on:
  workflow_run:
    workflows: [CI]
    types: [completed]
permissions:
  contents: read
  actions: read
  pull-requests: read
jobs:
  report:
    uses: gigaverse-app/ci-esta/.github/workflows/report.yml@v1
    with:
      run-id: ${{ github.event.workflow_run.id }}
      post-sticky: true
""",
    )
    report = inspect_adoption(tmp_path)
    assert "sticky-permissions" in {item.id for item in report.suggestions}


def test_per_lane_plural_receipts_and_strict_pr_evidence_marker(tmp_path: Path) -> None:
    """outputs.receipts (plural) satisfies reuse-receipt; marker missing head SHA is caught."""
    _write(
        tmp_path,
        ".github/workflows/ci.yml",
        """
name: CI
on: [pull_request, push]
permissions:
  actions: read
  checks: read
  contents: read
  pull-requests: read
jobs:
  plan:
    outputs:
      receipts: ${{ steps.evidence.outputs.receipts }}
    steps:
      - name: "PR evidence #${{ github.event.pull_request.number }}"
        if: github.event_name == 'pull_request'
        run: 'true'
      - id: evidence
        uses: gigaverse-app/ci-esta/actions/resolve-lane-evidence@v1
        with:
          lanes: '{"docker":"Docker"}'
          lanes-config: .github/ci-lanes.json
          reuse-after-merge: 'true'
  docker:
    name: Docker
    needs: plan
    steps:
      - name: ${{ fromJSON(needs.plan.outputs.receipts || '{}').docker || 'Uncached validation completed' }}
        run: 'true'
""",
    )
    report = inspect_adoption(tmp_path)
    ids = {item.id for item in report.suggestions}
    assert "reuse-receipt" not in ids
    assert "reuse-ownership-marker" in ids


# ---------------------------------------------------------------------------
# 5. Ergonomic ci-esta checkpoint init --workflows & clean --inputs errors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw_workflows", "expected"),
    [
        ("ci.yml", ["ci.yml"]),
        ("ci.yml,e2e.yml", ["ci.yml", "e2e.yml"]),
        ("ci.yml, e2e.yml", ["ci.yml", "e2e.yml"]),
        ('["ci.yml"]', ["ci.yml"]),
        ('["ci.yml", "e2e.yml"]', ["ci.yml", "e2e.yml"]),
    ],
)
def test_checkpoint_init_accepts_plain_csv_and_json_workflows(
    tmp_path: Path,
    raw_workflows: str,
    expected: list[str],
) -> None:
    output = tmp_path / "weekly-checkpoint.yml"
    assert cli_main(["checkpoint", "init", "--workflows", raw_workflows, "--output", str(output)]) == 0
    doc = yaml.safe_load(output.read_text(encoding="utf-8"))
    step_inputs = doc["jobs"]["dispatch"]["steps"][0]["with"]
    assert json.loads(step_inputs["workflows"]) == expected


@pytest.mark.parametrize(
    ("extra_args", "expected_fragment"),
    [
        (["--inputs", "{not-json"], "--inputs: invalid JSON"),
        (["--inputs", '["not-an-object"]'], "--inputs: expected a JSON object"),
        (["--workflows", "[not-json"], "--workflows: invalid JSON"),
        (["--workflows", "[123]"], "--workflows: JSON value must be an array"),
        (["--workflows", ""], "--workflows must not be empty"),
        (["--workflows", "../escape.yml"], "unique workflow filenames"),
    ],
)
def test_checkpoint_cli_emits_clean_exit_code_2_on_invalid_inputs_or_workflows(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra_args: list[str],
    expected_fragment: str,
) -> None:
    output = tmp_path / "weekly-checkpoint.yml"
    with pytest.raises(SystemExit) as exc_info:
        checkpoint_main(["init", "--output", str(output), *extra_args])
    assert exc_info.value.code == 2
    stderr = capsys.readouterr().err
    assert expected_fragment in stderr
    assert not output.exists()
