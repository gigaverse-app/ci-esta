"""Tests for unified CI diagnosis (`ci-esta doctor`, `ci_esta.doctor`)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ci_esta.cli import main as cli_main
from ci_esta.doctor import FindingSource, HealthStatus, Priority, diagnose
from ci_esta.scaffold import Feature, generate
from tests.ci_observability.waste_builders import A, B, C, at, job, run, save


def _write(root: Path, rel: str, content: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_doctor_ranks_measured_waste_before_static_bottlenecks_and_suggests_init_observer(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Shared example: basic ci.yml (services: postgres:15, no observe-ci.yml) + synthetic history.jsonl."""
    _write(
        tmp_path,
        ".github/workflows/ci.yml",
        """name: CI
on: [push, pull_request]
jobs:
  test:
    runs-on: ubuntu-latest
    services:
      postgres:
        image: postgres:15
    steps:
      - uses: actions/checkout@v7
      - run: pip install -r requirements.txt
      - run: pytest
""",
    )

    # Synthetic history with two distinct avoidable waste causes:
    # 1) SAME_CODE push repeat of 600s (10 min) on main (commit C)
    # 2) SUPERSEDED PR run on branch `feat` where 300s (5 min) ran after newer push arrived
    history_path = tmp_path / "history.jsonl"
    save(
        history_path,
        [
            run(101, "pull_request", "feat", A, at("10:00"), job(at("10:01"), at("10:11"), "test")),
            run(102, "pull_request", "feat", B, at("10:06"), job(at("10:07"), at("10:17"), "test")),
            run(103, "push", "main", C, at("11:00"), job(at("11:01"), at("11:11"), "test")),
            run(104, "push", "main", C, at("11:20"), job(at("11:21"), at("11:31"), "test")),
        ],
    )

    assert cli_main(["doctor", "--root", str(tmp_path), "--history", str(history_path), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["schema_version"] == "ci-esta/doctor/v1"
    assert payload["status"] == HealthStatus.NEEDS_ATTENTION.value
    assert payload["high_priority_count"] >= 4
    assert payload["history"]["runs"] == 4
    assert payload["history"]["saving_runner_seconds"] == 900.0

    findings = payload["findings"]
    assert [item["rank"] for item in findings] == list(range(1, len(findings) + 1))

    # Invariant I1: measured findings come first, sorted strictly by runner_seconds descending.
    measured = [item for item in findings if item["source"] == FindingSource.MEASURED.value]
    assert len(measured) == 2
    assert findings[:2] == measured
    assert measured[0]["runner_seconds"] == 600.0
    assert measured[0]["id"] == "waste:same_code"
    assert measured[0]["command"] == "ci-esta add evidence-reuse"
    assert measured[1]["runner_seconds"] == 300.0
    assert measured[1]["id"] == "waste:superseded"

    # Static bottleneck + adoption findings follow measured waste.
    by_id = {item["id"]: item for item in findings}
    assert "service-container-overhead" in by_id
    assert "postgres:15" in by_id["service-container-overhead"]["advice"]
    assert by_id["service-container-overhead"]["command"] == "ci-esta add evidence-reuse"

    assert "reporting" in by_id
    assert by_id["reporting"]["command"] == "ci-esta init observer"
    assert by_id["reporting"]["priority"] == Priority.HIGH.value

    assert "missing-reuse-after-merge" in by_id
    assert "no-cancel-rule" in by_id

    # Human-readable report shows concrete seconds and actionable scaffold commands.
    assert cli_main(["doctor", "--root", str(tmp_path), "--history", str(history_path)]) == 0
    rendered = capsys.readouterr().out
    assert "# CI-esta doctor" in rendered
    assert "600s" in rendered
    assert "300s" in rendered
    assert "ci-esta init observer" in rendered
    assert "ci-esta add evidence-reuse" in rendered
    assert "postgres:15" in rendered


def test_doctor_control_clean_repo_reports_healthy_with_zero_high_priority_findings(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Control: clean repo already wired with observe-ci.yml and no waste reports healthy."""
    _write(
        tmp_path,
        ".github/workflows/ci.yml",
        """name: CI
on:
  pull_request:
  push:
    branches: [main]
concurrency:
  group: ci-${{ github.event.pull_request.number || github.run_id }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}
jobs:
  plan:
    name: Evidence plan
    runs-on: ubuntu-latest
    timeout-minutes: 5
    outputs:
      receipt: ${{ steps.evidence.outputs.receipt || '' }}
      reused: ${{ steps.evidence.outputs.reused || '{}' }}
      lanes: ${{ steps.plan.outputs.lanes }}
    steps:
      - uses: actions/checkout@v7
      - uses: gigaverse-app/ci-esta/actions/plan-work@v1
        id: plan
      - uses: gigaverse-app/ci-esta/actions/resolve-previous-failures@v1
      - name: "PR evidence #${{ github.event.pull_request.number }} head ${{ github.event.pull_request.head.sha }}"
        if: ${{ github.event_name == 'pull_request' }}
        run: 'true'
      - uses: gigaverse-app/ci-esta/actions/resolve-lane-evidence@v1
        id: evidence
        with:
          planner-job: Evidence plan
          lanes: '{"tests":"Tests"}'
          reuse-after-merge: 'true'
          input-paths: '["src","tests"]'
  tests:
    name: Tests
    needs: plan
    if: ${{ !cancelled() && (needs.plan.result != 'success' || !fromJSON(needs.plan.outputs.reused || '{}').tests) }}
    runs-on: ubuntu-latest
    timeout-minutes: 15
    services:
      postgres:
        image: postgres:15
    steps:
      - uses: actions/checkout@v7
      - uses: gigaverse-app/ci-esta/actions/setup-cached-uv@v1
      - run: uv run --no-sync pytest
      - name: ${{ needs.plan.outputs.receipt || 'Uncached validation completed' }}
        run: 'true'
  gate:
    name: Validation gate
    needs: [plan, tests]
    if: ${{ !cancelled() }}
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - uses: gigaverse-app/ci-esta/actions/validation-gate@v1
""",
    )
    observer = generate(Feature.OBSERVER, root=tmp_path, sticky=True)
    _write(tmp_path, ".github/workflows/observe-ci.yml", observer.content)

    # Zero-waste history: a single clean PR run.
    history_path = tmp_path / "clean-history.jsonl"
    save(history_path, [run(201, "pull_request", "clean-pr", A, at("12:00"), job(at("12:01"), at("12:04"), "Tests"))])

    report = diagnose(tmp_path, history=history_path)
    assert report.status is HealthStatus.HEALTHY
    assert report.high_priority_count == 0
    assert report.findings == []
    assert report.history is not None
    assert report.history.saving_runner_seconds == 0.0

    assert cli_main(["doctor", "--root", str(tmp_path), "--history", str(history_path)]) == 0
    rendered = capsys.readouterr().out
    assert "healthy" in rendered.lower()
    assert "0 findings" in rendered


def test_doctor_detects_missing_reuse_after_merge_when_evidence_is_wired_without_it(tmp_path: Path) -> None:
    _write(
        tmp_path,
        ".github/workflows/ci.yml",
        """name: CI
on:
  pull_request:
  push:
    branches: [main]
concurrency:
  group: ci-${{ github.ref }}
  cancel-in-progress: true
jobs:
  plan:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - uses: gigaverse-app/ci-esta/actions/resolve-lane-evidence@v1
        with:
          lanes: '{"tests":"Tests"}'
          reuse-after-merge: 'false'
  tests:
    name: Tests
    needs: plan
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - run: pytest
      - name: ${{ needs.plan.outputs.receipt || 'done' }}
        run: 'true'
""",
    )
    report = diagnose(tmp_path)
    missing = [item for item in report.findings if item.id == "missing-reuse-after-merge"]
    assert len(missing) == 1
    assert missing[0].command == "ci-esta add evidence-reuse"
    assert "reuse-after-merge" in missing[0].advice


def test_doctor_recognizes_local_actions_and_skips_scheduled_only_service_checkpoints(tmp_path: Path) -> None:
    _write(
        tmp_path,
        ".github/workflows/ci.yml",
        """name: CI
on:
  pull_request:
  push:
    branches: [main]
concurrency:
  group: ci-${{ github.ref }}
  cancel-in-progress: true
jobs:
  plan:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    outputs:
      receipt: ${{ steps.evidence.outputs.receipt || '' }}
      admitted-lanes: ${{ steps.evidence.outputs.admitted-lanes }}
    steps:
      - name: "PR evidence #${{ github.event.pull_request.number }} head ${{ github.event.pull_request.head.sha }}"
        run: 'true'
      - uses: ./actions/resolve-lane-evidence
        id: evidence
        with:
          lanes: '{"tests":"Tests"}'
          reuse-after-merge: 'true'
  tests:
    name: Tests
    needs: plan
    if: ${{ !cancelled() && fromJSON(needs.plan.outputs.admitted-lanes || '{}').tests != false }}
    runs-on: ubuntu-latest
    timeout-minutes: 15
    services:
      postgres:
        image: postgres:15
    steps:
      - run: pytest
      - name: ${{ needs.plan.outputs.receipt || 'done' }}
        run: 'true'
""",
    )
    _write(
        tmp_path,
        ".github/workflows/nightly.yml",
        """name: Nightly
on:
  schedule:
    - cron: '0 3 * * *'
jobs:
  full:
    runs-on: ubuntu-latest
    timeout-minutes: 30
    services:
      postgres:
        image: postgres:15
    steps:
      - run: pytest
""",
    )
    report = diagnose(tmp_path)
    finding_ids = {item.id for item in report.findings}
    assert "missing-reuse-after-merge" not in finding_ids
    assert "service-container-overhead" not in finding_ids


def test_doctor_supports_ignore_and_handles_invalid_history_gracefully(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(
        tmp_path,
        ".github/workflows/ci.yml",
        """name: CI
on: [pull_request]
concurrency:
  group: ci-${{ github.ref }}
  cancel-in-progress: true
jobs:
  test:
    runs-on: ubuntu-latest
    timeout-minutes: 10
    services: postgres:15
    steps:
      - run: echo ok
""",
    )
    report = diagnose(tmp_path, ignore={"reporting", "service-container-overhead"})
    assert report.status is HealthStatus.HEALTHY
    assert report.high_priority_count == 0

    bad_history = tmp_path / "bad.jsonl"
    bad_history.write_text("{not valid json\n", encoding="utf-8")
    assert cli_main(["doctor", "--root", str(tmp_path), "--history", str(bad_history)]) == 2
    err = capsys.readouterr().err
    assert "ci-esta doctor:" in err
    assert "Traceback" not in err


def test_doctor_ranks_new_permission_guard_findings_high_with_fix_commands(tmp_path: Path) -> None:
    """doctor reads canonical SUGGESTION_METADATA from adoption.py without parallel-table drift."""
    _write(
        tmp_path,
        ".github/workflows/ci.yml",
        """name: CI
on: [pull_request, push]
permissions:
  contents: read
  actions: read
concurrency:
  group: ci-${{ github.ref }}
  cancel-in-progress: true
jobs:
  plan:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    outputs:
      receipt: ${{ steps.evidence.outputs.receipt }}
    steps:
      - name: "PR evidence #${{ github.event.pull_request.number }} head ${{ github.event.pull_request.head.sha }}"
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
    timeout-minutes: 10
    steps:
      - run: pytest
      - name: ${{ needs.plan.outputs.receipt || 'done' }}
        run: 'true'
""",
    )
    _write(
        tmp_path,
        ".github/workflows/observe-ci.yml",
        """name: CI report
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
    timeout-minutes: 5
    steps:
      - uses: gigaverse-app/ci-esta/actions/ci-observability@v1
        with:
          github-token: ${{ github.token }}
          run-id: ${{ github.event.workflow_run.id }}
""",
    )
    report = diagnose(tmp_path)
    by_id = {item.id: item for item in report.findings}
    assert by_id["reuse-after-merge-permissions"].priority is Priority.HIGH
    assert by_id["reuse-after-merge-permissions"].command == "ci-esta add evidence-reuse"
    assert by_id["sticky-permissions"].priority is Priority.HIGH
    assert by_id["sticky-permissions"].command == "ci-esta init observer"


def test_cli_help_lists_doctor_init_and_add(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        cli_main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "doctor" in out
    assert "init" in out
    assert "add" in out
