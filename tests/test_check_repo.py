"""Tests for the 3 adoption/waste false-positive fixes and unified `ci-esta check-repo`."""

from __future__ import annotations

import builtins
import json
import sys
from pathlib import Path

import pytest
import yaml

from ci_esta.adoption import inspect as inspect_adoption
from ci_esta.check_repo import CheckSource, CheckStatus, check_repo
from ci_esta.check_repo import main as check_repo_main
from ci_esta.doctor import HealthStatus, diagnose
from ci_esta.workflow_waste import workflow_waste

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write(root: Path, rel_path: str, content: str) -> Path:
    target = root / rel_path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


# ---------------------------------------------------------------------------
# 1. False-positive regression tests (+ negative controls)
# ---------------------------------------------------------------------------


def test_cross_os_matrix_runs_on_does_not_trigger_matrix_setup(tmp_path: Path) -> None:
    """Cross-OS matrix jobs (`runs-on: ${{ matrix.os }}`) cannot be packed onto one runner."""
    _write(
        tmp_path,
        ".github/workflows/ci.yml",
        """name: CI
on: [pull_request]
jobs:
  cross-os:
    runs-on: ${{ matrix.os }}
    strategy:
      matrix:
        os: [ubuntu-latest, windows-latest, macos-latest]
    steps:
      - run: pytest -q
  cross-runner-list:
    runs-on: [self-hosted, "${{ matrix.arch }}"]
    strategy:
      matrix:
        arch: [x64, arm64, ppc64]
    steps:
      - run: pytest -q
  cross-os-bracket:
    runs-on: ${{ matrix['os'] }}
    strategy:
      matrix:
        os: [ubuntu-latest, windows-latest, macos-latest]
    steps:
      - run: pytest -q
""",
    )
    report = inspect_adoption(tmp_path)
    jobs = {job.id: job for job in report.workflows[0].jobs}
    assert jobs["cross-os"].matrix_runner is True
    assert jobs["cross-runner-list"].matrix_runner is True
    assert jobs["cross-os-bracket"].matrix_runner is True
    assert "matrix-setup" not in {item.id for item in report.suggestions}


def test_same_os_python_version_matrix_still_triggers_matrix_setup(tmp_path: Path) -> None:
    """Negative control: a 3-entry same-OS Python version matrix IS a packing candidate."""
    _write(
        tmp_path,
        ".github/workflows/ci.yml",
        """name: CI
on: [pull_request]
jobs:
  tests:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        python-version: ['3.11', '3.12', '3.13']
    steps:
      - run: pytest -q
""",
    )
    report = inspect_adoption(tmp_path)
    assert report.workflows[0].jobs[0].matrix_runner is False
    matches = [item for item in report.suggestions if item.id == "matrix-setup"]
    assert len(matches) == 1
    assert "'tests'" in matches[0].advice


@pytest.mark.parametrize(
    ("job_id", "display_name"),
    [
        ("deploy", None),
        ("deploy-prod", None),
        ("prod_deploy", None),
        ("publish", None),
        ("publish-pypi", None),
        ("npm_publish", None),
        ("release", None),
        ("cut-release", None),
        ("release_artifacts", None),
        ("docs-site", "Deploy documentation"),
        ("wheel", "Publish to PyPI"),
        ("dist", "Cut Release"),
    ],
)
def test_deploy_publish_release_jobs_do_not_trigger_install_without_cache(
    job_id: str,
    display_name: str | None,
) -> None:
    """Deploy, publish, and release jobs intentionally avoid dependency caches."""
    job: dict[str, object] = {
        "runs-on": "ubuntu-latest",
        "timeout-minutes": 10,
        "steps": [
            {"uses": "actions/checkout@v7"},
            {"run": "npm ci"},
        ],
    }
    if display_name is not None:
        job["name"] = display_name
    doc = {
        "on": "workflow_dispatch",
        "jobs": {job_id: job},
    }
    ids = {item.id for item in workflow_waste({".github/workflows/release.yml": doc})}
    assert "install-without-cache" not in ids


def test_normal_test_job_still_triggers_install_without_cache() -> None:
    """Negative control: a normal test job installing dependencies without cache IS flagged."""
    doc = {
        "on": "pull_request",
        "concurrency": {"group": "ci-${{ github.ref }}", "cancel-in-progress": True},
        "jobs": {
            "test": {
                "name": "Unit tests",
                "runs-on": "ubuntu-latest",
                "timeout-minutes": 10,
                "steps": [
                    {"uses": "actions/checkout@v7"},
                    {"run": "npm ci"},
                    {"run": "npm test"},
                ],
            }
        },
    }
    waste = list(workflow_waste({".github/workflows/ci.yml": doc}))
    assert [item.id for item in waste] == ["install-without-cache"]
    assert "'test'" in waste[0].advice


@pytest.mark.parametrize(
    "trigger_yaml",
    [
        "on: workflow_dispatch",
        "on:\n  workflow_dispatch:",
        "on:\n  schedule:\n    - cron: '0 3 * * 1'",
        "on:\n  workflow_dispatch:\n  schedule:\n    - cron: '0 3 * * 1'",
    ],
)
def test_manual_or_scheduled_only_workflows_do_not_trigger_python_selection(
    tmp_path: Path,
    trigger_yaml: str,
) -> None:
    """Manual benchmarks and scheduled checkpoints should not be told to add affected-test selection."""
    _write(
        tmp_path,
        ".github/workflows/windows-performance.yml",
        f"""name: Windows benchmark
{trigger_yaml}
jobs:
  bench:
    runs-on: windows-latest
    steps:
      - run: pytest benchmarks/
""",
    )
    report = inspect_adoption(tmp_path)
    assert "python-selection" not in {item.id for item in report.suggestions}


@pytest.mark.parametrize(
    "trigger_yaml",
    [
        "on: pull_request",
        "on:\n  push:\n    branches: [main]",
        "on: [pull_request, workflow_dispatch]",
    ],
)
def test_pr_or_push_workflow_running_pytest_still_triggers_python_selection(
    tmp_path: Path,
    trigger_yaml: str,
) -> None:
    """Negative control: PR or push workflows running pytest without a selector ARE flagged."""
    _write(
        tmp_path,
        ".github/workflows/ci.yml",
        f"""name: CI
{trigger_yaml}
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: pytest -q
""",
    )
    report = inspect_adoption(tmp_path)
    matches = [item for item in report.suggestions if item.id == "python-selection"]
    assert len(matches) == 1
    assert matches[0].evidence == [".github/workflows/ci.yml"]


# ---------------------------------------------------------------------------
# 2. `ci-esta check-repo` end-to-end tests
# ---------------------------------------------------------------------------


def _write_clean_repo(root: Path, *, with_lanes_config: bool = False) -> None:
    """Write a clean, valid repository with a plain validation-gate and optional valid lanes-config."""
    plan_steps: list[dict[str, object]] = [
        {"uses": "actions/checkout@v7"},
    ]
    test_steps: list[dict[str, object]] = [
        {"uses": "actions/checkout@v7"},
        {"run": "pytest -q"},
    ]
    if with_lanes_config:
        _write(
            root,
            ".github/ci-lanes.json",
            json.dumps(
                {
                    "global_inputs": ["pyproject.toml"],
                    "lanes": {
                        "tests": {"inputs": ["src/**", "tests/**"]},
                    },
                },
                indent=2,
            ),
        )
        plan_steps.extend(
            [
                {
                    "name": "PR evidence #${{ github.event.pull_request.number }} head ${{ github.event.pull_request.head.sha }}",
                    "if": "github.event_name == 'pull_request'",
                    "run": "true",
                },
                {
                    "id": "evidence",
                    "uses": "gigaverse-app/ci-esta/actions/resolve-lane-evidence@v1",
                    "with": {
                        "lanes": '{"tests":"Tests"}',
                        "lanes-config": ".github/ci-lanes.json",
                        "reuse-after-merge": "true",
                    },
                },
            ]
        )
        test_steps.append(
            {
                "name": "${{ fromJSON(needs.plan.outputs.receipts || '{}').tests || 'Uncached validation completed' }}",
                "run": "true",
            }
        )

    workflow: dict[str, object] = {
        "name": "CI",
        "on": {
            "pull_request": None,
            "push": {"branches": ["main"]},
        },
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
            "plan": {
                "runs-on": "ubuntu-latest",
                "timeout-minutes": 5,
                "outputs": {"receipts": "${{ steps.evidence.outputs.receipts || '{}' }}"} if with_lanes_config else {},
                "steps": plan_steps,
            },
            "tests": {
                "name": "Tests",
                "needs": "plan",
                "runs-on": "ubuntu-latest",
                "timeout-minutes": 15,
                "steps": test_steps,
            },
            "gate": {
                "name": "Validation gate",
                "needs": ["plan", "tests"],
                "if": "${{ !cancelled() }}",
                "runs-on": "ubuntu-latest",
                "timeout-minutes": 5,
                "steps": [
                    {
                        "uses": "gigaverse-app/ci-esta/actions/validation-gate@v1",
                        "with": {"needs": "${{ toJSON(needs) }}"},
                    }
                ],
            },
        },
    }
    _write(root, ".github/workflows/ci.yml", yaml.safe_dump(workflow, sort_keys=False))


def test_check_repo_passes_on_clean_repo_with_gate_and_valid_lanes_config(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write_clean_repo(tmp_path, with_lanes_config=True)

    rc = check_repo_main(["--root", str(tmp_path), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["schema_version"] == "ci-esta/check-repo/v1"
    assert payload["status"] == CheckStatus.PASS.value
    assert payload["failures"] == []
    assert payload["checked_gates"] == [".github/workflows/ci.yml:Validation gate"]
    assert payload["checked_lanes_configs"] == [".github/ci-lanes.json"]

    assert check_repo_main(["--root", str(tmp_path)]) == 0
    rendered = capsys.readouterr().out
    assert "PASS:" in rendered
    assert ".github/ci-lanes.json" in rendered


def test_check_repo_fails_on_workflow_policy_base_branch_filter_and_release_scope_shallow(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write(
        tmp_path,
        ".github/workflows/ci.yml",
        """name: CI
on:
  pull_request:
    branches: [main]
permissions:
  contents: read
  pull-requests: read
concurrency:
  group: ci-${{ github.ref }}
  cancel-in-progress: true
jobs:
  scope:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: gigaverse-app/ci-esta/actions/release-scope@v1
        with:
          profile: python
          branch: release-please--branches--main
  always-job:
    if: always()
    needs: scope
    runs-on: ubuntu-latest
    steps:
      - run: echo done
""",
    )

    rc = check_repo_main(["--root", str(tmp_path), "--json"])
    assert rc == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == CheckStatus.FAIL.value
    ids = {item["id"] for item in payload["failures"]}
    assert "base-branch-filtered-trigger" in ids
    assert "release-scope-wiring" in ids
    assert "cancel-immune-job" in ids
    assert all(item["source"] == CheckSource.WORKFLOW_POLICY.value for item in payload["failures"])


def test_check_repo_fails_on_implicit_success_behind_skipped_ancestor(tmp_path: Path) -> None:
    _write(
        tmp_path,
        ".github/workflows/ci.yml",
        """name: CI
on: [pull_request]
jobs:
  early:
    if: github.event_name == 'push'
    runs-on: ubuntu-latest
    steps:
      - run: echo early
  plan:
    needs: early
    if: ${{ !cancelled() }}
    runs-on: ubuntu-latest
    steps:
      - run: echo plan
  downstream:
    needs: plan
    runs-on: ubuntu-latest
    steps:
      - run: echo downstream
""",
    )

    report = check_repo(tmp_path)
    assert not report.ok
    assert any(item.id == "implicit-success-job" and "downstream" in item.message for item in report.failures)


def test_check_repo_fails_on_broken_reuse_after_merge_and_sticky_permissions(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write(
        tmp_path,
        ".github/workflows/ci.yml",
        """name: CI
on:
  pull_request:
  push:
    branches: [main]
permissions:
  contents: read
  actions: read
concurrency:
  group: ci-${{ github.ref }}
  cancel-in-progress: true
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      receipt: ${{ steps.evidence.outputs.receipt }}
    steps:
      - name: "PR evidence #${{ github.event.pull_request.number }} head ${{ github.event.pull_request.head.sha }}"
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
    runs-on: ubuntu-latest
    steps:
      - run: pytest -q
      - name: ${{ needs.plan.outputs.receipt || 'done' }}
        run: 'true'
""",
    )
    _write(
        tmp_path,
        ".github/workflows/observe-ci.yml",
        """name: Observe CI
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
""",
    )

    rc = check_repo_main(["--root", str(tmp_path)])
    assert rc == 1
    out = capsys.readouterr().out
    assert "reuse-after-merge-permissions" in out
    assert "checks: read" in out
    assert "sticky-permissions" in out


@pytest.mark.parametrize("reuse_after_merge", ["true", "false"])
def test_check_repo_catches_missing_checks_read_on_resolve_lane_evidence(
    tmp_path: Path,
    reuse_after_merge: str,
) -> None:
    """INVARIANT: check-repo fails when resolve-lane-evidence runs with explicit permissions omitting checks: read."""
    _write_clean_repo(tmp_path, with_lanes_config=True)
    wf_path = tmp_path / ".github/workflows/ci.yml"
    doc = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    del doc["permissions"]["checks"]
    for step in doc["jobs"]["plan"]["steps"]:
        if "resolve-lane-evidence" in str(step.get("uses", "")):
            step["with"]["reuse-after-merge"] = reuse_after_merge
    wf_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    report = check_repo(tmp_path)
    assert not report.ok
    expected_id = "reuse-after-merge-permissions" if reuse_after_merge == "true" else "resolve-lane-evidence-permissions"
    matching = [item for item in report.failures if item.id == expected_id]
    assert len(matching) == 1
    assert "checks: read" in matching[0].message
    assert any(
        item.id == "workflow-adoption" and "checks: read" in item.message
        for item in report.failures
    )


@pytest.mark.parametrize(
    ("lanes_config_obj", "expected_fragment"),
    [
        (
            {"extends": "workflow", "lanes": {"tests": {"inputs": ["src/**"]}}},
            "extends",
        ),
        (
            {"global_inputs": ["pyproject.toml"], "lanes": {"tests": {"roots": ["tests"], "inputs": ["src/**"]}}},
            "roots",
        ),
        (
            {
                "global_inputs": ["pyproject.toml"],
                "rules": [{"match": "src/**", "lanes": ["tests"]}],
                "lanes": {"tests": {"inputs": ["src/**"]}},
            },
            "rules",
        ),
    ],
    ids=["extends-without-global-inputs", "roots-in-lane", "rules-present"],
)
def test_check_repo_fails_on_unsound_lanes_config_referenced_by_resolve_lane_evidence(
    tmp_path: Path,
    lanes_config_obj: dict[str, object],
    expected_fragment: str,
) -> None:
    _write_clean_repo(tmp_path, with_lanes_config=True)
    _write(tmp_path, ".github/ci-lanes.json", json.dumps(lanes_config_obj, indent=2))

    report = check_repo(tmp_path)
    assert not report.ok
    lanes_failures = [item for item in report.failures if item.id == "lanes-config-invalid"]
    assert len(lanes_failures) == 1
    assert lanes_failures[0].source is CheckSource.LANES_CONFIG
    assert expected_fragment in lanes_failures[0].message


def test_check_repo_fails_when_referenced_lanes_config_file_is_missing(tmp_path: Path) -> None:
    _write_clean_repo(tmp_path, with_lanes_config=True)
    (tmp_path / ".github/ci-lanes.json").unlink()

    report = check_repo(tmp_path)
    assert not report.ok
    assert any(item.id == "lanes-config-invalid" and "does not exist" in item.message for item in report.failures)


def test_check_repo_rejects_symlinked_lanes_config(tmp_path: Path) -> None:
    _write_clean_repo(tmp_path, with_lanes_config=True)
    real_file = tmp_path / ".github/real-lanes.json"
    lanes_file = tmp_path / ".github/ci-lanes.json"
    real_file.write_text(lanes_file.read_text(encoding="utf-8"), encoding="utf-8")
    lanes_file.unlink()
    lanes_file.symlink_to(real_file)

    report = check_repo(tmp_path)
    assert not report.ok
    assert any(item.id == "lanes-config-invalid" and "symlink" in item.message for item in report.failures)


def test_check_repo_allows_shared_lanes_config_when_referenced_lane_uses_closed_inputs(tmp_path: Path) -> None:
    """A shared lanes file may define `roots` on another lane as long as lanes passed to resolve-lane-evidence use closed inputs."""
    _write_clean_repo(tmp_path, with_lanes_config=True)
    _write(
        tmp_path,
        ".github/ci-lanes.json",
        json.dumps(
            {
                "global_inputs": ["pyproject.toml"],
                "lanes": {
                    "tests": {"inputs": ["src/**", "tests/**"]},
                    "other_pytest_lane": {"roots": ["other_tests"]},
                },
            },
            indent=2,
        ),
    )

    report = check_repo(tmp_path)
    assert report.ok, report.failures


def test_check_repo_catches_validation_gate_drift_and_skips_required_mode_with_note(tmp_path: Path) -> None:
    _write_clean_repo(tmp_path)
    # Add an extra validation job outside the gate -> workflow_adoption.check() catches it.
    wf_path = tmp_path / ".github/workflows/ci.yml"
    doc = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    doc["jobs"]["lint"] = {"runs-on": "ubuntu-latest", "timeout-minutes": 5, "steps": [{"run": "ruff check ."}]}
    wf_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    failing = check_repo(tmp_path)
    assert not failing.ok
    assert any(item.id == "workflow-adoption" and "outside the aggregate gate" in item.message for item in failing.failures)

    # Switching the gate to explicit `required:` mode skips workflow-adoption cleanly with an info note.
    doc["jobs"]["gate"]["steps"][0]["with"]["required"] = '{"plan":true,"tests":true}'
    wf_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    skipped = check_repo(tmp_path)
    assert skipped.ok, skipped.failures
    assert any("required:" in note for note in skipped.notes)


def test_check_repo_gracefully_skips_workflow_adoption_when_selection_extra_is_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_clean_repo(tmp_path)
    real_import = builtins.__import__

    def _missing_selection(name: str, *args: object, **kwargs: object) -> object:
        if name == "ci_esta.testing.workflow_adoption" or name.startswith("pytest_selective"):
            raise ModuleNotFoundError("No module named 'pytest_selective'", name="pytest_selective")
        return real_import(name, *args, **kwargs)

    monkeypatch.delitem(sys.modules, "ci_esta.testing.workflow_adoption", raising=False)
    monkeypatch.setattr(builtins, "__import__", _missing_selection)

    report = check_repo(tmp_path)
    assert report.ok
    assert any("selection" in note and "pytest_selective" in note for note in report.notes)


def test_check_repo_strict_catches_stale_reviews_and_no_cancel_rule(tmp_path: Path) -> None:
    _write_clean_repo(tmp_path)
    # Remove concurrency block to trigger `no-cancel-rule` (strict-only) and add a stale review.
    wf_path = tmp_path / ".github/workflows/ci.yml"
    doc = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    del doc["concurrency"]
    wf_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    _write(
        tmp_path,
        ".github/ci-esta-reviewed.yaml",
        """reviewed:
  - suggestion: matrix-setup
    evidence: .github/workflows/deleted.yml
    reason: Workflow was removed.
""",
    )

    non_strict = check_repo(tmp_path, strict=False)
    assert non_strict.ok, non_strict.failures
    assert any("stale" in note.lower() for note in non_strict.notes)

    strict_report = check_repo(tmp_path, strict=True)
    assert not strict_report.ok
    ids = {item.id for item in strict_report.failures}
    assert ids == {"stale-review", "no-cancel-rule"}

    # `--ignore` suppresses chosen check IDs cleanly.
    ignored = check_repo(tmp_path, strict=True, ignore={"stale-review", "no-cancel-rule"})
    assert ignored.ok


def test_check_repo_strict_ignore_does_not_create_false_stale_review(tmp_path: Path) -> None:
    """Ignoring an active reviewed finding ID must not turn its recorded review into a false stale-review failure."""
    _write_clean_repo(tmp_path)
    wf_path = tmp_path / ".github/workflows/ci.yml"
    doc = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    del doc["concurrency"]
    wf_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    _write(
        tmp_path,
        ".github/ci-esta-reviewed.yaml",
        """reviewed:
  - suggestion: no-cancel-rule
    evidence: .github/workflows/ci.yml
    reason: Every run must finish.
""",
    )

    report = check_repo(tmp_path, strict=True, ignore={"no-cancel-rule"})
    assert report.ok, report.failures


def test_check_repo_exit_code_2_on_missing_root_or_invalid_reviewed_file(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert check_repo_main(["--root", str(tmp_path / "does-not-exist")]) == 2
    assert "does not exist" in capsys.readouterr().err

    _write_clean_repo(tmp_path)
    _write(tmp_path, ".github/ci-esta-reviewed.yaml", "reviewed: []\n")
    assert check_repo_main(["--root", str(tmp_path)]) == 2
    err = capsys.readouterr().err
    assert "ci-esta-reviewed.yaml" in err
    assert "Traceback" not in err


def test_check_repo_dogfoods_ci_esta_repository_cleanly() -> None:
    """Dogfood: ci-esta itself passes `check_repo` (including strict mode) and `doctor` reports healthy."""
    report = check_repo(REPO_ROOT, strict=True)
    assert report.ok, report.failures
    assert report.inspected_workflows >= 1
    assert check_repo_main(["--root", str(REPO_ROOT), "--strict"]) == 0

    doctor_report = diagnose(REPO_ROOT)
    assert doctor_report.status is HealthStatus.HEALTHY
    assert doctor_report.high_priority_count == 0
    assert doctor_report.findings == []

    # Also verify our `matrix-setup` fix eliminated the real false positive on public-actions.yml!
    adoption = inspect_adoption(REPO_ROOT)
    assert "matrix-setup" not in {item.id for item in adoption.suggestions}
    assert "failed-first" not in {item.id for item in adoption.suggestions}


def test_check_repo_blocks_gha_cache_in_shell_by_default(tmp_path: Path) -> None:
    """`gha-cache-in-shell` is a blocking violation in `check-repo` even without `--strict`."""
    _write_clean_repo(tmp_path)
    wf_path = tmp_path / ".github/workflows/ci.yml"
    doc = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    doc["jobs"]["tests"]["steps"].append(
        {"run": "docker buildx build --cache-from type=gha --cache-to type=gha,mode=max ."}
    )
    wf_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    report = check_repo(tmp_path, strict=False)
    assert not report.ok
    matching = [item for item in report.failures if item.id == "gha-cache-in-shell"]
    assert len(matching) == 1
    assert matching[0].source is CheckSource.ADOPTION
    assert "'tests'" in matching[0].message

    # Adding crazy-max/ghaction-github-runtime earlier in the same job clears the failure.
    doc["jobs"]["tests"]["steps"].insert(0, {"uses": "crazy-max/ghaction-github-runtime@v3"})
    wf_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    assert check_repo(tmp_path, strict=False).ok


def test_check_repo_strict_enforces_reuse_after_merge_starves_cache(tmp_path: Path) -> None:
    """`reuse-after-merge-starves-cache` is strict-only in `check-repo` and suppressible with `--ignore`."""
    _write_clean_repo(tmp_path, with_lanes_config=True)
    wf_path = tmp_path / ".github/workflows/ci.yml"
    doc = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    doc["jobs"]["plan"]["outputs"]["reused"] = "${{ steps.evidence.outputs.reused || '{}' }}"
    doc["jobs"]["tests"]["if"] = (
        "${{ !cancelled() && (needs.plan.result != 'success' || !fromJSON(needs.plan.outputs.reused || '{}').tests) }}"
    )
    doc["jobs"]["gate"]["steps"][0]["with"]["required"] = '{"plan":true,"tests":true}'
    doc["jobs"]["tests"]["steps"].insert(
        1,
        {
            "uses": "docker/build-push-action@v6",
            "with": {
                "context": ".",
                "cache-from": "type=gha",
                "cache-to": "${{ github.event_name != 'pull_request' && 'type=gha,mode=max' || '' }}",
            },
        },
    )
    wf_path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    # Non-strict check-repo passes (finding is strict-only).
    non_strict = check_repo(tmp_path, strict=False)
    assert non_strict.ok, non_strict.failures

    # Strict check-repo fails with `reuse-after-merge-starves-cache`.
    strict_report = check_repo(tmp_path, strict=True)
    assert not strict_report.ok
    matching = [item for item in strict_report.failures if item.id == "reuse-after-merge-starves-cache"]
    assert len(matching) == 1
    assert matching[0].source is CheckSource.ADOPTION
    assert "'tests'" in matching[0].message

    # `--ignore reuse-after-merge-starves-cache` suppresses cleanly.
    assert check_repo(tmp_path, strict=True, ignore={"reuse-after-merge-starves-cache"}).ok


def test_load_repo_lanes_config_handles_relative_and_symlinked_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`load_repo_lanes_config` resolves `root` before containment checks while still blocking symlinked configs."""
    from ci_esta.workflow_contracts import load_repo_lanes_config

    real_root = tmp_path / "real_repo"
    _write(
        real_root,
        ".github/ci-lanes.json",
        json.dumps({"global_inputs": [".github/ci-lanes.json"], "lanes": {"tests": {"inputs": ["src/**"]}}}),
    )

    # Relative Path(".") must succeed when cwd is the repo root.
    monkeypatch.chdir(real_root)
    rel_path, parsed_rel, err_kind, err_msg = load_repo_lanes_config(Path("."), ".github/ci-lanes.json")
    assert (rel_path, err_kind, err_msg) == (".github/ci-lanes.json", None, None)
    assert parsed_rel is not None

    # Symlinked root directory pointing to real_root must also succeed.
    symlink_root = tmp_path / "linked_repo"
    symlink_root.symlink_to(real_root, target_is_directory=True)
    sym_path, parsed_sym, sym_kind, sym_msg = load_repo_lanes_config(symlink_root, ".github/ci-lanes.json")
    assert (sym_path, sym_kind, sym_msg) == (".github/ci-lanes.json", None, None)
    assert parsed_sym is not None

    # Negative control: a symlinked lanes-config file inside the repo is still rejected.
    target = _write(real_root, "outside-target.json", '{"global_inputs":[],"lanes":{}}')
    linked_cfg = real_root / ".github/linked-lanes.json"
    linked_cfg.symlink_to(target)
    bad_path, bad_parsed, bad_kind, bad_msg = load_repo_lanes_config(symlink_root, ".github/linked-lanes.json")
    assert bad_path == ".github/linked-lanes.json"
    assert bad_parsed is None
    assert bad_kind == "file"
    assert bad_msg is not None and "symlink" in bad_msg


def test_workflow_contracts_imports_resources_lazily() -> None:
    """Importing `ci_esta.workflow_contracts` does not eagerly import `ci_esta.resources`."""
    import subprocess

    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys, ci_esta.workflow_contracts; assert 'ci_esta.resources' not in sys.modules",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
