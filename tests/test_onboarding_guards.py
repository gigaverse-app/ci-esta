"""Regression tests for CI-esta onboarding guards and checkpoint CLI ergonomics."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from ci_esta.adoption import inspect as inspect_adoption
from ci_esta.checkpoint import main as checkpoint_main
from ci_esta.cli import main as cli_main
from ci_esta.doctor import Priority, diagnose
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


# ---------------------------------------------------------------------------
# 6. reuse-after-merge-starves-cache & gha-cache-in-shell (adoption + doctor)
# ---------------------------------------------------------------------------


def _starvation_workflow(
    *,
    triggers: object = None,
    reuse_after_merge: object = "true",
    allow_reuse: object = "OMIT",
    job_if: str | None = "${{ !cancelled() && !fromJSON(needs.plan.outputs.reused || '{}').docker }}",
    extra_steps: list[dict[str, object]],
) -> dict[str, object]:
    evidence_with: dict[str, object] = {
        "lanes": '{"docker":"Docker"}',
        "input-paths": '["Dockerfile","src"]',
        "reuse-after-merge": reuse_after_merge,
    }
    if allow_reuse != "OMIT":
        evidence_with["allow-reuse"] = allow_reuse
    docker_job: dict[str, object] = {
        "name": "Docker",
        "needs": "plan",
        "runs-on": "ubuntu-latest",
        "timeout-minutes": 15,
        "steps": [
            {"uses": "actions/checkout@v7"},
            *extra_steps,
            {
                "name": "${{ needs.plan.outputs.receipt || 'No execution receipt' }}",
                "run": "true",
            },
        ],
    }
    if job_if is not None:
        docker_job["if"] = job_if
    return {
        "name": "CI",
        "on": triggers if triggers is not None else {"pull_request": None, "push": {"branches": ["main"]}},
        "permissions": {"actions": "read", "checks": "read", "contents": "read", "pull-requests": "read"},
        "concurrency": {"group": "ci-${{ github.ref }}", "cancel-in-progress": "${{ github.event_name == 'pull_request' }}"},
        "jobs": {
            "plan": {
                "runs-on": "ubuntu-latest",
                "timeout-minutes": 5,
                "outputs": {
                    "receipt": "${{ steps.evidence.outputs.receipt }}",
                    "reused": "${{ steps.evidence.outputs.reused }}",
                    "admitted-lanes": "${{ steps.evidence.outputs.admitted-lanes }}",
                    "lanes": "${{ steps.evidence.outputs.admitted-lanes }}",
                },
                "steps": [
                    {
                        "name": "PR evidence #${{ github.event.pull_request.number }} head ${{ github.event.pull_request.head.sha }}",
                        "if": "github.event_name == 'pull_request'",
                        "run": "true",
                    },
                    {
                        "id": "evidence",
                        "uses": "gigaverse-app/ci-esta/actions/resolve-lane-evidence@v1",
                        "with": evidence_with,
                    },
                ],
            },
            "docker": docker_job,
        },
    }


@pytest.mark.parametrize(
    ("cache_to", "job_if", "triggers"),
    [
        # Case A1: github.event_name != 'pull_request'
        (
            "${{ github.event_name != 'pull_request' && 'type=gha,mode=max' || '' }}",
            "${{ !cancelled() && !fromJSON(needs.plan.outputs.reused || '{}').docker }}",
            None,
        ),
        # Case A2: github.event_name == 'push'
        (
            "${{ github.event_name == 'push' && 'type=gha,mode=max,scope=app' || '' }}",
            "${{ fromJSON(needs.plan.outputs.admitted-lanes).docker }}",
            None,
        ),
        # Case A3: github.ref == 'refs/heads/main'
        (
            "${{ github.ref == 'refs/heads/main' && 'type=gha,mode=max' || '' }}",
            "${{ fromJSON(needs.plan.outputs.lanes).docker }}",
            None,
        ),
        # Case A4: compound push + ref with bracketed output guard
        (
            "${{ github.event_name == 'push' && github.ref == 'refs/heads/main' && 'type=gha,mode=max' || '' }}",
            "${{ fromJSON(needs.plan.outputs['admitted-lanes']).docker }}",
            None,
        ),
        # Case A5: push-only cache-to still starves even when workflow also has a schedule trigger
        (
            "${{ github.event_name == 'push' && 'type=gha,mode=max' || '' }}",
            "${{ !cancelled() && !fromJSON(needs.plan.outputs.reused || '{}').docker }}",
            {"pull_request": None, "push": {"branches": ["main"]}, "schedule": [{"cron": "0 3 * * *"}]},
        ),
        # Case A6: multiline YAML expression
        (
            "${{\n  github.event_name != 'pull_request'\n  && 'type=gha,mode=max'\n  || ''\n}}\n",
            "${{ !cancelled() && !fromJSON(needs.plan.outputs.reused || '{}').docker }}",
            None,
        ),
    ],
)
def test_reuse_after_merge_starves_cache_flags_docker_build_push_cache_to(
    tmp_path: Path,
    cache_to: str,
    job_if: str,
    triggers: object,
) -> None:
    doc = _starvation_workflow(
        triggers=triggers,
        job_if=job_if,
        extra_steps=[
            {
                "uses": "docker/build-push-action@v6",
                "with": {"context": ".", "cache-from": "type=gha", "cache-to": cache_to},
            }
        ],
    )
    _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(doc, sort_keys=False))

    report = inspect_adoption(tmp_path)
    matches = [item for item in report.suggestions if item.id == "reuse-after-merge-starves-cache"]
    assert len(matches) == 1
    assert matches[0].evidence == [".github/workflows/ci.yml"]
    assert "'docker'" in matches[0].advice
    assert "docker-stage-key@v1" in matches[0].advice
    assert "promote-merged-pr-timings" in matches[0].advice


@pytest.mark.parametrize(
    ("save_if", "triggers"),
    [
        ("github.event_name != 'pull_request'", None),
        ("github.event_name == 'push'", None),
        ("github.ref == 'refs/heads/main'", None),
        ("${{ github.event_name == 'push' && steps.cache.outputs.cache-hit != 'true' }}", None),
        ("github.event_name != 'pull_request' && steps.cache.outputs.cache-hit != 'true'", None),
        ("!(github.event_name == 'pull_request')", None),
        (
            "github.event_name == 'push'",
            {"pull_request": None, "push": {"branches": ["main"]}, "schedule": [{"cron": "0 3 * * *"}]},
        ),
    ],
)
def test_reuse_after_merge_starves_cache_flags_actions_cache_save(
    tmp_path: Path,
    save_if: str,
    triggers: object,
) -> None:
    doc = _starvation_workflow(
        triggers=triggers,
        extra_steps=[
            {
                "if": save_if,
                "uses": "actions/cache/save@v5",
                "with": {"path": "/tmp/cache", "key": "app-v1"},
            }
        ],
    )
    _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(doc, sort_keys=False))

    matches = [item for item in inspect_adoption(tmp_path).suggestions if item.id == "reuse-after-merge-starves-cache"]
    assert len(matches) == 1
    assert "'docker'" in matches[0].advice


@pytest.mark.parametrize(
    ("kwargs",),
    [
        # reuse-after-merge is not 'true'
        (
            {
                "reuse_after_merge": "false",
                "extra_steps": [
                    {
                        "uses": "docker/build-push-action@v6",
                        "with": {"cache-to": "${{ github.event_name == 'push' && 'type=gha,mode=max' || '' }}"},
                    }
                ],
            },
        ),
        # allow-reuse is 'false'
        (
            {
                "allow_reuse": "false",
                "extra_steps": [
                    {
                        "uses": "docker/build-push-action@v6",
                        "with": {"cache-to": "${{ github.event_name == 'push' && 'type=gha,mode=max' || '' }}"},
                    }
                ],
            },
        ),
        # Job is NOT gated by the lane planner (always runs on push to main)
        (
            {
                "job_if": None,
                "extra_steps": [
                    {
                        "uses": "docker/build-push-action@v6",
                        "with": {"cache-to": "${{ github.event_name == 'push' && 'type=gha,mode=max' || '' }}"},
                    }
                ],
            },
        ),
        # Conditional base-stage key runs on PR misses (exact docker-stage-key recipe)
        (
            {
                "extra_steps": [
                    {
                        "id": "base-key",
                        "uses": "gigaverse-app/ci-esta/actions/docker-stage-key@v1",
                        "with": {"targets": "runtime-base\nruntime-on\ncli", "prefix": "docker-base-warm"},
                    },
                    {
                        "id": "base-warm",
                        "uses": "actions/cache/restore@v5",
                        "with": {
                            "path": "/tmp/docker-base-warm",
                            "key": "${{ steps.base-key.outputs.key }}",
                            "lookup-only": True,
                        },
                    },
                    {
                        "uses": "docker/build-push-action@v6",
                        "with": {
                            "cache-from": "type=gha,scope=app-base",
                            "cache-to": "${{ steps.base-warm.outputs.cache-hit != 'true' && 'type=gha,mode=max,scope=app-base' || '' }}",
                        },
                    },
                    {
                        "if": "steps.base-warm.outputs.cache-hit != 'true'",
                        "uses": "actions/cache/save@v5",
                        "with": {"path": "/tmp/docker-base-warm", "key": "${{ steps.base-key.outputs.key }}"},
                    },
                ],
            },
        ),
        # push OR base-stage miss also warms on PRs
        (
            {
                "extra_steps": [
                    {
                        "uses": "docker/build-push-action@v6",
                        "with": {
                            "cache-to": "${{ (github.event_name == 'push' || steps.base-warm.outputs.cache-hit != 'true') && 'type=gha,mode=max' || '' }}"
                        },
                    }
                ],
            },
        ),
        # push OR schedule runs on schedule
        (
            {
                "extra_steps": [
                    {
                        "uses": "docker/build-push-action@v6",
                        "with": {
                            "cache-to": "${{ (github.event_name == 'push' || github.event_name == 'schedule') && 'type=gha,mode=max' || '' }}"
                        },
                    },
                    {
                        "if": "github.event_name == 'push' || github.event_name == 'schedule'",
                        "uses": "actions/cache/save@v5",
                        "with": {"path": "/tmp/cache", "key": "app-v1"},
                    },
                ],
            },
        ),
        # Non-empty fallback still writes cache on PRs
        (
            {
                "extra_steps": [
                    {
                        "uses": "docker/build-push-action@v6",
                        "with": {
                            "cache-to": "${{ github.event_name == 'push' && 'type=gha,mode=max' || 'type=gha,mode=min' }}"
                        },
                    }
                ],
            },
        ),
        # Unconditional cache-to writes on PRs
        (
            {
                "extra_steps": [
                    {
                        "uses": "docker/build-push-action@v6",
                        "with": {"cache-to": "type=gha,mode=max"},
                    }
                ],
            },
        ),
        # github.event_name != 'pull_request' with a schedule trigger warms on schedule
        (
            {
                "triggers": {"pull_request": None, "push": {"branches": ["main"]}, "schedule": [{"cron": "0 3 * * *"}]},
                "extra_steps": [
                    {
                        "uses": "docker/build-push-action@v6",
                        "with": {"cache-to": "${{ github.event_name != 'pull_request' && 'type=gha,mode=max' || '' }}"},
                    },
                    {
                        "if": "github.event_name != 'pull_request'",
                        "uses": "actions/cache/save@v5",
                        "with": {"path": "/tmp/cache", "key": "app-v1"},
                    },
                ],
            },
        ),
        # Dedicated scheduled/manual cache-warmer workflow
        (
            {
                "triggers": {"schedule": [{"cron": "0 3 * * *"}], "workflow_dispatch": None},
                "extra_steps": [
                    {
                        "uses": "docker/build-push-action@v6",
                        "with": {"cache-to": "${{ github.event_name == 'push' && 'type=gha,mode=max' || '' }}"},
                    }
                ],
            },
        ),
    ],
)
def test_reuse_after_merge_starves_cache_has_zero_false_positives(
    tmp_path: Path,
    kwargs: dict[str, object],
) -> None:
    doc = _starvation_workflow(**kwargs)
    _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(doc, sort_keys=False))

    ids = {item.id for item in inspect_adoption(tmp_path).suggestions}
    assert "reuse-after-merge-starves-cache" not in ids


def test_doctor_surfaces_gha_cache_in_shell_and_reuse_after_merge_starves_cache_as_high(
    tmp_path: Path,
) -> None:
    doc = _starvation_workflow(
        extra_steps=[
            {
                "uses": "docker/build-push-action@v6",
                "with": {
                    "cache-from": "type=gha",
                    "cache-to": "${{ github.event_name != 'pull_request' && 'type=gha,mode=max' || '' }}",
                },
            },
            {"run": "docker buildx build --cache-from type=gha ."},
        ]
    )
    _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(doc, sort_keys=False))

    report = diagnose(tmp_path)
    by_id = {item.id: item for item in report.findings}
    assert "gha-cache-in-shell" in by_id
    assert by_id["gha-cache-in-shell"].priority is Priority.HIGH
    assert "reuse-after-merge-starves-cache" in by_id
    assert by_id["reuse-after-merge-starves-cache"].priority is Priority.HIGH


def test_reuse_after_merge_starves_cache_handles_case_insensitive_planner_id_and_disabled_step(
    tmp_path: Path,
) -> None:
    doc = _starvation_workflow(
        extra_steps=[
            {
                "if": "${{ false }}",
                "uses": "docker/build-push-action@v6",
                "with": {"cache-to": "${{ github.event_name == 'push' && 'type=gha,mode=max' || '' }}"},
            }
        ]
    )
    # Disabled step should not trigger.
    _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(doc, sort_keys=False))
    assert "reuse-after-merge-starves-cache" not in {item.id for item in inspect_adoption(tmp_path).suggestions}

    # Mixed-case planner job ID referenced in lowercase `needs.plan.outputs.reused` should still trigger.
    jobs = doc["jobs"]
    assert isinstance(jobs, dict)
    jobs["Plan"] = jobs.pop("plan")
    jobs["docker"]["needs"] = "Plan"
    jobs["docker"]["steps"][1] = {
        "uses": "docker/build-push-action@v6",
        "with": {"cache-to": "${{ github.event_name == 'push' && 'type=gha,mode=max' || '' }}"},
    }
    _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(doc, sort_keys=False))
    assert "reuse-after-merge-starves-cache" in {item.id for item in inspect_adoption(tmp_path).suggestions}


def test_reuse_after_merge_starves_cache_ref_name_dispatch_and_push_override(tmp_path: Path) -> None:
    # `github.ref_name == 'main'` is also starved under reuse-after-merge.
    ref_name_doc = _starvation_workflow(
        extra_steps=[
            {
                "uses": "docker/build-push-action@v6",
                "with": {"cache-to": "${{ github.ref_name == 'main' && 'type=gha,mode=max' || '' }}"},
            }
        ]
    )
    _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(ref_name_doc, sort_keys=False))
    assert "reuse-after-merge-starves-cache" in {item.id for item in inspect_adoption(tmp_path).suggestions}

    # `(push || workflow_dispatch)` without schedule is still starved on normal PR->merge cycles.
    dispatch_doc = _starvation_workflow(
        triggers={"pull_request": None, "push": {"branches": ["main"]}, "workflow_dispatch": None},
        extra_steps=[
            {
                "uses": "docker/build-push-action@v6",
                "with": {
                    "cache-to": "${{ (github.event_name == 'push' || github.event_name == 'workflow_dispatch') && 'type=gha,mode=max' || '' }}"
                },
            }
        ],
    )
    _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(dispatch_doc, sort_keys=False))
    assert "reuse-after-merge-starves-cache" in {item.id for item in inspect_adoption(tmp_path).suggestions}

    # Job that explicitly opts out of post-merge skipping via `github.event_name == 'push' || ...` is NOT starved.
    push_override_doc = _starvation_workflow(
        job_if="${{ github.event_name == 'push' || fromJSON(needs.plan.outputs.lanes).docker }}",
        extra_steps=[
            {
                "uses": "docker/build-push-action@v6",
                "with": {"cache-to": "${{ github.event_name == 'push' && 'type=gha,mode=max' || '' }}"},
            }
        ],
    )
    _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(push_override_doc, sort_keys=False))
    assert "reuse-after-merge-starves-cache" not in {item.id for item in inspect_adoption(tmp_path).suggestions}


# ---------------------------------------------------------------------------
# 6. Lane-input scoping & per-lane receipt poka-yoke guards
# ---------------------------------------------------------------------------


def _multi_lane_workflow(
    *,
    lanes: object = '{"backend":"Backend","frontend":"Frontend"}',
    input_paths: object = "OMIT",
    lanes_config: object = "OMIT",
    lane_input_paths: object = "OMIT",
    lane_keys: object = "OMIT",
    allow_reuse: object = "OMIT",
    plan_outputs: dict[str, object] | None = None,
    backend_receipt_name: str = "${{ fromJSON(needs.plan.outputs.receipts || '{}').backend || 'Uncached' }}",
    frontend_receipt_name: str = "${{ fromJSON(needs.plan.outputs.receipts || '{}').frontend || 'Uncached' }}",
    plan_job_id: str = "plan",
    workflow_env: dict[str, object] | None = None,
) -> dict[str, object]:
    evidence_with: dict[str, object] = {
        "lanes": lanes,
        "reuse-after-merge": "true",
    }
    if input_paths != "OMIT":
        evidence_with["input-paths"] = input_paths
    if lanes_config != "OMIT":
        evidence_with["lanes-config"] = lanes_config
    if lane_input_paths != "OMIT":
        evidence_with["lane-input-paths"] = lane_input_paths
    if lane_keys != "OMIT":
        evidence_with["lane-keys"] = lane_keys
    if allow_reuse != "OMIT":
        evidence_with["allow-reuse"] = allow_reuse

    outputs = (
        plan_outputs
        if plan_outputs is not None
        else {
            "receipts": "${{ steps.evidence.outputs.receipts || '{}' }}",
            "reused": "${{ steps.evidence.outputs.reused || '{}' }}",
        }
    )
    doc: dict[str, object] = {
        "name": "CI",
        "on": {"pull_request": None, "push": {"branches": ["main"]}},
        "permissions": {
            "actions": "read",
            "checks": "read",
            "contents": "read",
            "pull-requests": "read",
        },
        "concurrency": {
            "group": "ci-${{ github.ref }}",
            "cancel-in-progress": "${{ github.event_name == 'pull_request' }}",
        },
        "jobs": {
            plan_job_id: {
                "runs-on": "ubuntu-latest",
                "timeout-minutes": 5,
                "outputs": outputs,
                "steps": [
                    {
                        "name": "PR evidence #${{ github.event.pull_request.number }} head ${{ github.event.pull_request.head.sha }}",
                        "if": "github.event_name == 'pull_request'",
                        "run": "true",
                    },
                    {
                        "id": "evidence",
                        "uses": "gigaverse-app/ci-esta/actions/resolve-lane-evidence@v1",
                        "with": evidence_with,
                    },
                ],
            },
            "backend": {
                "name": "Backend",
                "needs": plan_job_id,
                "runs-on": "ubuntu-latest",
                "timeout-minutes": 10,
                "steps": [
                    {"run": "echo backend"},
                    {"name": backend_receipt_name, "run": "true"},
                ],
            },
            "frontend": {
                "name": "Frontend",
                "needs": plan_job_id,
                "runs-on": "ubuntu-latest",
                "timeout-minutes": 10,
                "steps": [
                    {"run": "echo frontend"},
                    {"name": frontend_receipt_name, "run": "true"},
                ],
            },
        },
    }
    if workflow_env:
        doc["env"] = workflow_env
    return doc


@pytest.mark.parametrize(
    ("input_paths", "workflow_env"),
    [
        ('["backend","frontend",".github/workflows/ci.yml"]', None),
        ("${{ steps.inputs.outputs.paths }}", None),
        ("${{ env.GLOBAL_PATHS }}", {"GLOBAL_PATHS": '["backend","frontend"]'}),
    ],
    ids=["literal-array", "dynamic-step-output", "env-reference"],
)
def test_coarse_lane_inputs_flags_multi_lane_shared_input_paths(
    tmp_path: Path,
    input_paths: str,
    workflow_env: dict[str, object] | None,
) -> None:
    """INVARIANT: >=2 independent lanes sharing one global input-paths without lanes-config/lane-input-paths is flagged."""
    from ci_esta.check_repo import check_repo

    doc = _multi_lane_workflow(
        input_paths=input_paths,
        workflow_env=workflow_env,
        plan_outputs={
            "receipt": "${{ steps.evidence.outputs.receipt || '' }}",
            "reused": "${{ steps.evidence.outputs.reused || '{}' }}",
        },
        backend_receipt_name="${{ needs.plan.outputs.receipt || 'Uncached' }}",
        frontend_receipt_name="${{ needs.plan.outputs.receipt || 'Uncached' }}",
    )
    _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(doc, sort_keys=False))

    report = inspect_adoption(tmp_path)
    matches = [item for item in report.suggestions if item.id == "coarse-lane-inputs"]
    assert len(matches) == 1
    assert matches[0].evidence == [".github/workflows/ci.yml"]
    assert "2 lanes" in matches[0].advice
    assert "ci-esta replay" in matches[0].advice

    # Surfaces as medium in doctor with fix command, and remains advisory (non-blocking) in check-repo.
    doctor_report = diagnose(tmp_path)
    by_id = {item.id: item for item in doctor_report.findings}
    assert by_id["coarse-lane-inputs"].priority is Priority.MEDIUM
    assert by_id["coarse-lane-inputs"].command == "ci-esta add evidence-reuse"
    assert check_repo(tmp_path, strict=True).ok


@pytest.mark.parametrize(
    "kwargs",
    [
        # Whole-tree mode (omitted input-paths)
        {"input_paths": "OMIT"},
        # Empty input-paths array
        {"input_paths": "[]"},
        # Single lane with global input-paths
        {"lanes": '{"backend":"Backend"}', "input_paths": '["backend"]'},
        # Single logical planner lane expanded across matrix cells via lane-keys
        {
            "lanes": '{"py311":"Tests (3.11)","py314":"Tests (3.14)"}',
            "lane_keys": '{"tests":["py311","py314"]}',
            "input_paths": '["src","tests"]',
        },
        # Per-lane lanes-config present
        {"lanes_config": ".github/ci-lanes.json", "input_paths": '["pyproject.toml"]'},
        # Per-lane lane-input-paths present
        {"lane_input_paths": '{"backend":["backend/**"],"frontend":["frontend/**"]}', "input_paths": '["pyproject.toml"]'},
        # Disabled reuse
        {"input_paths": '["backend","frontend"]', "allow_reuse": "false"},
    ],
    ids=[
        "whole-tree",
        "empty-input-paths",
        "single-lane",
        "single-logical-matrix-lane",
        "uses-lanes-config",
        "uses-lane-input-paths",
        "allow-reuse-false",
    ],
)
def test_coarse_lane_inputs_has_zero_false_positives(tmp_path: Path, kwargs: dict[str, object]) -> None:
    doc = _multi_lane_workflow(**kwargs)
    _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(doc, sort_keys=False))
    if kwargs.get("lanes_config") == ".github/ci-lanes.json":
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

    assert "coarse-lane-inputs" not in {item.id for item in inspect_adoption(tmp_path).suggestions}


@pytest.mark.parametrize(
    ("global_inputs", "expected_tokens"),
    [
        ([".github/**", "pyproject.toml"], [".github/**"]),
        ([".github/", "pyproject.toml"], [".github"]),
        (["**"], ["**"]),
        (["README.md", ".github/ci-lanes.json"], ["README.md"]),
        (["docs/**", "documentation/**", "CHANGELOG.md", "**/*.md"], ["docs/**", "documentation/**", "CHANGELOG.md", "**/*.md"]),
        ([".github/**", "README.md", "docs"], [".github/**", "README.md", "docs"]),
    ],
)
def test_overbroad_global_inputs_flags_catchall_ci_and_docs_patterns(
    tmp_path: Path,
    global_inputs: list[str],
    expected_tokens: list[str],
) -> None:
    """INVARIANT: Catch-all .github/** and pure docs entries in lanes-config global_inputs are flagged."""
    from ci_esta.check_repo import check_repo

    _write(
        tmp_path,
        ".github/ci-lanes.json",
        json.dumps(
            {
                "global_inputs": global_inputs,
                "lanes": {
                    "backend": {"inputs": ["backend/**"]},
                    "frontend": {"inputs": ["frontend/**"]},
                },
            }
        ),
    )
    doc = _multi_lane_workflow(lanes_config=".github/ci-lanes.json")
    _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(doc, sort_keys=False))

    report = inspect_adoption(tmp_path)
    matches = [item for item in report.suggestions if item.id == "overbroad-global-inputs"]
    assert len(matches) == 1
    assert matches[0].evidence == [".github/workflows/ci.yml", ".github/ci-lanes.json"]
    for token in expected_tokens:
        assert token in matches[0].advice

    # Medium in doctor, advisory (non-blocking) in check-repo.
    doctor_report = diagnose(tmp_path)
    by_id = {item.id: item for item in doctor_report.findings}
    assert by_id["overbroad-global-inputs"].priority is Priority.MEDIUM
    assert check_repo(tmp_path, strict=True).ok


def test_overbroad_global_inputs_also_checks_inline_input_paths_in_per_lane_mode(tmp_path: Path) -> None:
    doc = _multi_lane_workflow(
        lane_input_paths='{"backend":["backend/**"],"frontend":["frontend/**"]}',
        input_paths='[".github/**","README.md"]',
    )
    _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(doc, sort_keys=False))

    matches = [item for item in inspect_adoption(tmp_path).suggestions if item.id == "overbroad-global-inputs"]
    assert len(matches) == 1
    assert ".github/**" in matches[0].advice
    assert "README.md" in matches[0].advice


def test_overbroad_global_inputs_has_zero_false_positives_on_narrow_globals_and_lane_scoped_docs(
    tmp_path: Path,
) -> None:
    """Narrow workflow/config globals and README/docs scoped to a specific lane are never flagged."""
    _write(
        tmp_path,
        ".github/ci-lanes.json",
        json.dumps(
            {
                "global_inputs": [
                    ".github/ci-lanes.json",
                    ".github/workflows/ci.yml",
                    ".github/actions/shared/**",
                    "pyproject.toml",
                    "uv.lock",
                    "docs/openapi.json",
                ],
                "lanes": {
                    "backend": {"inputs": ["backend/**", "README.md"]},
                    "frontend": {"inputs": ["frontend/**", "docs/**"]},
                },
            }
        ),
    )
    doc = _multi_lane_workflow(lanes_config=".github/ci-lanes.json")
    _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(doc, sort_keys=False))

    ids = {item.id for item in inspect_adoption(tmp_path).suggestions}
    assert "overbroad-global-inputs" not in ids
    assert "coarse-lane-inputs" not in ids
    assert "per-lane-receipt-mismatch" not in ids


@pytest.mark.parametrize(
    ("plan_outputs", "backend_receipt", "frontend_receipt", "expected_fragment"),
    [
        # Planner only exports singular receipt and lane jobs read singular receipt
        (
            {"receipt": "${{ steps.evidence.outputs.receipt || '' }}"},
            "${{ needs.plan.outputs.receipt || 'Uncached' }}",
            "${{ needs.plan.outputs.receipt || 'Uncached' }}",
            "exports singular `steps.evidence.outputs.receipt` without `steps.evidence.outputs.receipts`",
        ),
        # Planner exports both receipts and receipt, but one lane job forgot to migrate
        (
            {
                "receipts": "${{ steps.evidence.outputs.receipts || '{}' }}",
                "receipt": "${{ steps.evidence.outputs.receipt || '' }}",
            },
            "${{ fromJSON(needs.plan.outputs.receipts || '{}').backend || 'Uncached' }}",
            "${{ needs.plan.outputs.receipt || 'Uncached' }}",
            "'frontend'",
        ),
        # Planner exports receipts only, but a lane job still reads legacy singular receipt
        (
            {"receipts": "${{ steps.evidence.outputs.receipts || '{}' }}"},
            "${{ needs.plan.outputs.receipt || 'Uncached' }}",
            "${{ fromJSON(needs.plan.outputs.receipts || '{}').frontend || 'Uncached' }}",
            "'backend'",
        ),
    ],
    ids=["planner-singular-only", "one-lane-unmigrated", "lane-reads-missing-singular"],
)
def test_per_lane_receipt_mismatch_catches_silent_zero_reuse_and_blocks_check_repo(
    tmp_path: Path,
    plan_outputs: dict[str, object],
    backend_receipt: str,
    frontend_receipt: str,
    expected_fragment: str,
) -> None:
    """INVARIANT: Multi-lane per-lane resolve-lane-evidence reading singular outputs.receipt fails check-repo."""
    from ci_esta.check_repo import CheckSource, check_repo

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
    doc = _multi_lane_workflow(
        lanes_config=".github/ci-lanes.json",
        plan_outputs=plan_outputs,
        backend_receipt_name=backend_receipt,
        frontend_receipt_name=frontend_receipt,
    )
    _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(doc, sort_keys=False))

    adoption = inspect_adoption(tmp_path)
    matches = [item for item in adoption.suggestions if item.id == "per-lane-receipt-mismatch"]
    assert len(matches) == 1
    assert expected_fragment in matches[0].advice

    # High priority in doctor AND blocking in check-repo (even without --strict).
    doctor_report = diagnose(tmp_path)
    by_id = {item.id: item for item in doctor_report.findings}
    assert by_id["per-lane-receipt-mismatch"].priority is Priority.HIGH
    assert by_id["per-lane-receipt-mismatch"].command == "ci-esta add evidence-reuse"

    check_report = check_repo(tmp_path, strict=False)
    assert not check_report.ok
    blocking = [item for item in check_report.failures if item.id == "per-lane-receipt-mismatch"]
    assert len(blocking) == 1
    assert blocking[0].source is CheckSource.ADOPTION


@pytest.mark.parametrize(
    "kwargs",
    [
        # Single-lane lanes-config still populates singular receipt at runtime
        {
            "lanes": '{"backend":"Backend"}',
            "lanes_config": ".github/ci-lanes.json",
            "plan_outputs": {"receipt": "${{ steps.evidence.outputs.receipt || '' }}"},
            "backend_receipt_name": "${{ needs.plan.outputs.receipt || 'Uncached' }}",
            "frontend_receipt_name": "echo done",
        },
        # Single logical matrix lane via lane-keys shares one identical receipt
        {
            "lanes": '{"py311":"Tests (3.11)","py314":"Tests (3.14)"}',
            "lane_keys": '{"backend":["py311","py314"]}',
            "lanes_config": ".github/ci-lanes.json",
            "plan_outputs": {"receipt": "${{ steps.evidence.outputs.receipt || '' }}"},
            "backend_receipt_name": "${{ needs.plan.outputs.receipt || 'Uncached' }}",
            "frontend_receipt_name": "${{ needs.plan.outputs.receipt || 'Uncached' }}",
        },
        # Global mode (not per-lane) with singular receipt
        {
            "input_paths": '["backend","frontend"]',
            "plan_outputs": {"receipt": "${{ steps.evidence.outputs.receipt || '' }}"},
            "backend_receipt_name": "${{ needs.plan.outputs.receipt || 'Uncached' }}",
            "frontend_receipt_name": "${{ needs.plan.outputs.receipt || 'Uncached' }}",
        },
        # Defensive step reading plural receipts with singular fallback
        {
            "lanes_config": ".github/ci-lanes.json",
            "plan_outputs": {
                "receipts": "${{ steps.evidence.outputs.receipts || '{}' }}",
                "receipt": "${{ steps.evidence.outputs.receipt || '' }}",
            },
            "backend_receipt_name": "${{ fromJSON(needs.plan.outputs.receipts || '{}').backend || needs.plan.outputs.receipt || 'Uncached' }}",
            "frontend_receipt_name": "${{ fromJSON(needs.plan.outputs.receipts || '{}').frontend || 'Uncached' }}",
        },
    ],
    ids=["single-lane", "single-logical-matrix-lane", "global-mode", "plural-with-fallback"],
)
def test_per_lane_receipt_mismatch_has_zero_false_positives(tmp_path: Path, kwargs: dict[str, object]) -> None:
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
    doc = _multi_lane_workflow(**kwargs)
    _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(doc, sort_keys=False))

    assert "per-lane-receipt-mismatch" not in {item.id for item in inspect_adoption(tmp_path).suggestions}


def test_overbroad_global_inputs_flags_github_workflows_and_actions_catchalls(tmp_path: Path) -> None:
    _write(
        tmp_path,
        ".github/ci-lanes.json",
        json.dumps(
            {
                "global_inputs": [".github/workflows/**", ".github/actions/**"],
                "lanes": {
                    "backend": {"inputs": ["backend/**"]},
                    "frontend": {"inputs": ["frontend/**"]},
                },
            }
        ),
    )
    doc = _multi_lane_workflow(lanes_config=".github/ci-lanes.json")
    _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(doc, sort_keys=False))

    matches = [item for item in inspect_adoption(tmp_path).suggestions if item.id == "overbroad-global-inputs"]
    assert len(matches) == 1
    assert ".github/workflows/**" in matches[0].advice
    assert ".github/actions/**" in matches[0].advice


def test_per_lane_receipt_mismatch_flags_single_lane_keys_group_with_distinct_cell_inputs(tmp_path: Path) -> None:
    _write(
        tmp_path,
        ".github/ci-lanes.json",
        json.dumps(
            {
                "global_inputs": [".github/ci-lanes.json", ".github/workflows/ci.yml"],
                "lanes": {
                    "linux": {"inputs": ["src/**"]},
                    "windows": {"inputs": ["src/**", "scripts/windows/**"]},
                },
            }
        ),
    )
    doc = _multi_lane_workflow(
        lanes='{"linux":"Tests (Linux)","windows":"Tests (Windows)"}',
        lane_keys='{"tests":["linux","windows"]}',
        lanes_config=".github/ci-lanes.json",
        plan_outputs={"receipt": "${{ steps.evidence.outputs.receipt || '' }}"},
        backend_receipt_name="${{ needs.plan.outputs.receipt || 'Uncached' }}",
        frontend_receipt_name="${{ needs.plan.outputs.receipt || 'Uncached' }}",
    )
    _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(doc, sort_keys=False))

    assert "per-lane-receipt-mismatch" in {item.id for item in inspect_adoption(tmp_path).suggestions}


def test_planner_job_mismatch_blocks_check_repo_when_display_name_differs(tmp_path: Path) -> None:
    from ci_esta.check_repo import CheckSource, check_repo

    doc = _multi_lane_workflow(lanes_config=".github/ci-lanes.json")
    jobs = doc["jobs"]
    assert isinstance(jobs, dict)
    jobs["plan"]["name"] = "CI evidence plan"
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
    _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(doc, sort_keys=False))

    matches = [item for item in inspect_adoption(tmp_path).suggestions if item.id == "planner-job-mismatch"]
    assert len(matches) == 1
    assert "planner-job: CI evidence plan" in matches[0].advice

    check_report = check_repo(tmp_path, strict=False)
    assert not check_report.ok
    blocking = [item for item in check_report.failures if item.id == "planner-job-mismatch"]
    assert len(blocking) == 1
    assert blocking[0].source is CheckSource.ADOPTION

    # Passing the matching planner-job clears the finding.
    evidence_step = jobs["plan"]["steps"][1]
    evidence_step["with"]["planner-job"] = "CI evidence plan"
    _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(doc, sort_keys=False))
    assert "planner-job-mismatch" not in {item.id for item in inspect_adoption(tmp_path).suggestions}
    assert check_repo(tmp_path, strict=False).ok

    # Explicit mismatched planner-job is also flagged.
    evidence_step["with"]["planner-job"] = "Wrong planner name"
    _write(tmp_path, ".github/workflows/ci.yml", yaml.safe_dump(doc, sort_keys=False))
    assert "planner-job-mismatch" in {item.id for item in inspect_adoption(tmp_path).suggestions}
