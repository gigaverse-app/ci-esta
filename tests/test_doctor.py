"""Tests for unified CI diagnosis (`ci-esta doctor`, `ci_esta.doctor`)."""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timedelta
from pathlib import Path

import httpx
import pytest

from ci_esta import doctor
from ci_esta.ci_observability.step_breakdown import (
    CACHE_OVERHEAD_MIN_TOTAL_SECONDS,
    CONTAINER_INIT_MIN_MEDIAN_SECONDS,
    CONTAINER_INIT_MIN_TOTAL_SECONDS,
    SETUP_DOMINATED_MIN_TOTAL_SECONDS,
    StepBucket,
    analyze_step_breakdown,
    classify_step_bucket,
)
from ci_esta.ci_observability.waste.history import RunLineV1
from ci_esta.cli import main as cli_main
from ci_esta.doctor import FindingSource, HealthStatus, Priority, diagnose
from ci_esta.scaffold import Feature, generate
from tests.ci_observability.actions_api import CREATED, REPOSITORY, ActionsApi, stamp
from tests.ci_observability.waste_builders import UNREAD, A, B, C, at, job, run, save, step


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


def _clean_workflow(root: Path, *, with_observer: bool = True) -> None:
    _write(
        root,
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
    if with_observer:
        observer = generate(Feature.OBSERVER, root=root, sticky=True)
        _write(root, ".github/workflows/observe-ci.yml", observer.content)


def _api_job_with_steps(
    job_id: int,
    name: str,
    start: datetime,
    step_specs: list[tuple[str, int]],
    *,
    queue_seconds: int = 12,
) -> dict:
    created = start - timedelta(seconds=queue_seconds)
    cursor = start
    steps = []
    for number, (step_name, seconds) in enumerate(step_specs, start=1):
        end = cursor + timedelta(seconds=seconds)
        steps.append(
            {
                "number": number,
                "name": step_name,
                "status": "completed",
                "conclusion": "success",
                "started_at": stamp(cursor),
                "completed_at": stamp(end),
            }
        )
        cursor = end
    return {
        "id": job_id,
        "name": name,
        "run_attempt": 1,
        "status": "completed",
        "conclusion": "success",
        "created_at": stamp(created),
        "started_at": stamp(start),
        "completed_at": stamp(cursor),
        "labels": ["ubuntu-latest"],
        "runner_name": f"runner-{job_id}",
        "steps": steps,
    }


@pytest.mark.parametrize(
    "step_name, prior, expected",
    [
        ("Initialize containers", frozenset(), StepBucket.CONTAINERS),
        ("Stop containers", frozenset(), StepBucket.CONTAINERS),
        ("Run actions/cache@v4", frozenset(), StepBucket.CACHE),
        ("Post Run actions/cache@v4", frozenset({"Run actions/cache@v4"}), StepBucket.CACHE),
        ("Run gigaverse-app/ci-esta/actions/setup-cached-uv@v1", frozenset(), StepBucket.CACHE),
        ("Run actions/checkout@v7", frozenset(), StepBucket.SETUP_INSTALL),
        ("Run astral-sh/setup-uv@v5", frozenset(), StepBucket.SETUP_INSTALL),
        ("Run docker build", frozenset(), StepBucket.BUILD),
        ("Run pytest --cache-clear", frozenset(), StepBucket.TESTS),
        ("lake build", frozenset(), StepBucket.TESTS),
        ("Complete job", frozenset(), StepBucket.OTHER),
    ],
)
def test_step_bucket_classification_reuses_lifecycle_phases(
    step_name: str, prior: frozenset[str], expected: StepBucket
) -> None:
    """INVARIANT: Step bucketing classifies container, cache, setup, build, test, and teardown steps deterministically."""
    assert classify_step_bucket(step_name, prior_step_names=prior) is expected


def test_doctor_step_breakdown_detects_container_setup_and_cache_overhead_and_ranks_measured_first(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """INVARIANT I1 & I3: Intra-job overhead findings fire from measured history and rank by runner_seconds."""
    _clean_workflow(tmp_path, with_observer=False)

    # 6 completed runs, each with 1 job burning 25s container init, 25s setup, 35s cache, 10s build, 25s tests, 5s other
    # Totals across 6 jobs:
    # - container init: 150s (>= 120s), median 25s (>= 15s) -> container-init-overhead
    # - cache (restore + Post save): 210s (>= 180s), 28.0% (>= 20%) -> cache-overhead
    # - non-test setup (containers 162s + setup 150s + cache 210s = 522s >= 300s, 68.5% >= 50%, tests 19.7% < 50%)
    #   -> setup-dominated-ci
    # - queue: 10s per job -> 60s total, 10s median
    history_lines = []
    for idx in range(6):
        start = at("10:01", day=idx + 1)
        created = start - timedelta(seconds=10)
        end = start + timedelta(seconds=127)
        job_steps = [
            step("Set up job", 5),
            step("Initialize containers", 25),
            step("Run actions/checkout@v7", 10),
            step("Run actions/setup-python@v5", 10),
            step("Run actions/cache@v4", 20),
            step("Run docker build", 10),
            step("Run pytest", 25),
            step("Post Run actions/cache@v4", 15),
            step("Stop containers", 2),
            step("Complete job", 5),
        ]
        history_lines.append(
            run(
                300 + idx,
                "pull_request",
                f"feat-{idx}",
                f"{idx:040x}",
                at("10:00", day=idx + 1),
                job(start, end, "tests", steps=job_steps, created_at=created),
            )
        )
    history_path = tmp_path / "overhead.jsonl"
    save(history_path, history_lines)

    report = diagnose(tmp_path, history=history_path)
    assert report.step_breakdown is not None
    sb = report.step_breakdown
    assert sb.runs == 6
    assert sb.jobs_with_steps == 6
    assert sb.jobs_with_queue == 6
    assert sb.total_queue_seconds == 60.0
    assert sb.median_queue_seconds == 10.0
    assert sb.total_step_seconds == 762.0

    buckets = {item.bucket: item for item in sb.buckets}
    assert buckets[StepBucket.CONTAINERS].seconds == 162.0
    assert buckets[StepBucket.SETUP_INSTALL].seconds == 150.0
    assert buckets[StepBucket.CACHE].seconds == 210.0
    assert buckets[StepBucket.BUILD].seconds == 60.0
    assert buckets[StepBucket.TESTS].seconds == 150.0
    assert buckets[StepBucket.OTHER].seconds == 30.0

    # Measured findings come before static adoption findings (`reporting`) and sort by runner_seconds descending.
    measured = [item for item in report.findings if item.source is FindingSource.MEASURED]
    assert [item.id for item in measured] == [
        "setup-dominated-ci",
        "cache-overhead",
        "container-init-overhead",
    ]
    assert report.findings[:3] == measured
    assert measured[0].runner_seconds == 522.0
    assert measured[1].runner_seconds == 210.0
    assert measured[2].runner_seconds == 150.0
    assert "gigaverse-app/ci-esta/actions/setup-native-postgres@v1" in measured[2].advice
    assert "resolve-lane-evidence" in measured[2].advice
    assert measured[2].jobs == 6

    assert doctor.main(["--root", str(tmp_path), "--history", str(history_path)]) == 0
    rendered = capsys.readouterr().out
    assert "## Step breakdown" in rendered
    assert "| containers |" in rendered
    assert "| cache |" in rendered
    assert "queue time:" in rendered


def test_doctor_step_breakdown_negative_control_healthy_test_dominated_history(tmp_path: Path) -> None:
    """Negative control: test-dominated runs with small setup/cache/containers trigger 0 step findings."""
    _clean_workflow(tmp_path, with_observer=True)

    history_lines = []
    for idx in range(5):
        start = at("10:01", day=idx + 1)
        end = start + timedelta(seconds=220)
        job_steps = [
            step("Initialize containers", 5),
            step("Run actions/checkout@v7", 5),
            step("Run actions/cache@v4", 10),
            step("Run pytest", 200),
            step("Skipped cleanup", 60, conclusion="skipped"),
        ]
        history_lines.append(
            run(
                400 + idx,
                "pull_request",
                f"clean-{idx}",
                f"{idx + 10:040x}",
                at("10:00", day=idx + 1),
                job(start, end, "tests", steps=job_steps),
            )
        )
    history_path = tmp_path / "healthy.jsonl"
    save(history_path, history_lines)

    report = diagnose(tmp_path, history=history_path)
    assert report.step_breakdown is not None
    # Unknown queue timestamps must remain None, never 0.0 (Invariant I2).
    assert report.step_breakdown.jobs_with_queue == 0
    assert report.step_breakdown.total_queue_seconds is None
    assert report.step_breakdown.findings == []
    assert report.findings == []
    assert report.status is HealthStatus.HEALTHY

    # History without steps or queue timestamps yields step_breakdown=None (Invariant I2).
    stepless_path = tmp_path / "stepless.jsonl"
    save(
        stepless_path,
        [run(501, "pull_request", "s", A, at("10:00"), job(at("10:01"), at("10:05"), "tests", steps=UNREAD))],
    )
    stepless_report = diagnose(tmp_path, history=stepless_path)
    assert stepless_report.step_breakdown is None


def test_doctor_live_repository_mode_collects_caches_and_ranks_measured_findings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """E2E live mode via httpx.MockTransport: exercises RunHistoryCollector, JobCache, waste, and step breakdown."""
    secret_token = "ghp_super_secret_test_token_do_not_leak"
    monkeypatch.setenv("GH_TOKEN", secret_token)
    _clean_workflow(tmp_path, with_observer=False)

    api = ActionsApi()
    for idx in range(6):
        created = CREATED + timedelta(hours=idx)
        start = created + timedelta(seconds=30)
        api.add(
            100 + idx,
            [
                _api_job_with_steps(
                    1000 + idx,
                    "tests",
                    start,
                    [
                        ("Initialize containers", 30),
                        ("Run actions/checkout@v7", 15),
                        ("Run actions/cache@v4", 40),
                        ("Run pytest", 20),
                    ],
                    queue_seconds=15,
                )
            ],
            created=created,
        )
        # Distinct branches/SHAs except runs 104 & 105 which repeat the same push on main (105s waste).
        api.runs[100 + idx]["head_branch"] = "main" if idx >= 4 else f"pr-{idx}"
        api.runs[100 + idx]["event"] = "push" if idx >= 4 else "pull_request"
        api.runs[100 + idx]["head_sha"] = C if idx >= 4 else f"{idx + 1:040x}"

    cache_dir = tmp_path / "cache"
    argv = [
        "--root",
        str(tmp_path),
        "--repository",
        REPOSITORY,
        "--since",
        "2026-12-01",
        "--limit",
        "50",
        "--cache-dir",
        str(cache_dir),
        "--json",
    ]
    assert doctor.main(argv, transport=httpx.MockTransport(api)) == 0
    captured = capsys.readouterr()
    assert secret_token not in captured.out
    assert secret_token not in captured.err

    payload = json.loads(captured.out)
    assert payload["history"]["repository"] == REPOSITORY
    assert payload["history"]["runs"] == 6
    assert payload["step_breakdown"]["jobs_with_steps"] == 6
    assert payload["step_breakdown"]["total_queue_seconds"] == 90.0

    measured = [item for item in payload["findings"] if item["source"] == FindingSource.MEASURED.value]
    assert {item["id"] for item in measured} >= {
        "setup-dominated-ci",
        "cache-overhead",
        "container-init-overhead",
        "waste:same_code",
    }
    # Proven avoidable waste (`waste:*`) ranks ahead of raw intra-job overhead, each descending by runner_seconds.
    waste_items = [item for item in measured if item["id"].startswith("waste:")]
    step_items = [item for item in measured if not item["id"].startswith("waste:")]
    assert measured == [*waste_items, *step_items]
    assert [item["runner_seconds"] for item in waste_items] == sorted(
        (item["runner_seconds"] for item in waste_items), reverse=True
    )
    assert [item["runner_seconds"] for item in step_items] == sorted(
        (item["runner_seconds"] for item in step_items), reverse=True
    )
    assert payload["findings"][: len(measured)] == measured

    # Second run reuses JobCache: zero additional `/jobs` REST calls!
    job_requests_before = [path for path in api.requests if path.endswith("/jobs")]
    assert len(job_requests_before) == 6
    api.requests.clear()
    assert doctor.main(argv, transport=httpx.MockTransport(api)) == 0
    capsys.readouterr()
    assert [path for path in api.requests if path.endswith("/jobs")] == []


def test_doctor_live_repository_errors_and_empty_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _clean_workflow(tmp_path, with_observer=True)

    # Missing token returns exit code 2.
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert doctor.main(["--root", str(tmp_path), "--repository", REPOSITORY]) == 2
    assert "no GitHub token" in capsys.readouterr().err

    # Combining --history and --repository is rejected with exit code 2.
    history_path = tmp_path / "h.jsonl"
    history_path.write_text("", encoding="utf-8")
    with pytest.raises(SystemExit) as stopped:
        doctor.main(["--root", str(tmp_path), "--repository", REPOSITORY, "--history", str(history_path)])
    assert stopped.value.code == 2

    # Empty live window degrades gracefully instead of failing.
    monkeypatch.setenv("GH_TOKEN", "test-token")
    empty_api = ActionsApi()
    assert (
        doctor.main(
            [
                "--root",
                str(tmp_path),
                "--repository",
                REPOSITORY,
                "--since",
                "2026-12-01",
                "--cache-dir",
                str(tmp_path / "cache"),
                "--json",
            ],
            transport=httpx.MockTransport(empty_api),
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["history"] is None
    assert payload["step_breakdown"] is None
    assert any("No completed runs found" in note for note in payload["limitations"])


def test_doctor_stale_checkout_note_suggests_git_fetch_origin(tmp_path: Path) -> None:
    """When run history references commits missing from checkout, doctor explicitly suggests `git fetch origin`."""
    _clean_workflow(tmp_path, with_observer=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=tmp_path, check=True, capture_output=True)

    history_path = tmp_path / "missing-commits.jsonl"
    save(
        history_path,
        [
            run(601, "pull_request", "feat", A, at("10:00"), job(at("10:01"), at("10:05"), "Tests")),
            run(602, "push", "main", B, at("10:10"), job(at("10:11"), at("10:15"), "Tests")),
        ],
    )
    report = diagnose(tmp_path, history=history_path, default_branch="main")
    assert any("git fetch origin" in note for note in report.limitations)
    rendered = doctor.render(report)
    assert "git fetch origin" in rendered


@pytest.mark.parametrize(
    "flags, expected_exit",
    [
        ([], 0),
        (["--fail-on", "high"], 0),
        (["--fail-on", "medium"], 1),
        (["--fail-on", "low"], 1),
        (["--fail-on-stale-reviews"], 0),
    ],
    ids=["no-ratchet", "fail-on-high-passes", "fail-on-medium-fails", "fail-on-low-fails", "no-stale-reviews"],
)
def test_doctor_fail_on_ratchet_exit_codes_for_medium_only_repo(
    tmp_path: Path, flags: list[str], expected_exit: int, capsys: pytest.CaptureFixture[str]
) -> None:
    """INVARIANT I3: `--fail-on` exits 1 iff any finding meets or exceeds the configured severity."""
    # Repo with 0 high-priority findings and a medium finding (`no-time-limit`).
    _write(
        tmp_path,
        ".github/workflows/ci.yml",
        """name: CI
on: [pull_request]
concurrency:
  group: ci-${{ github.ref }}
  cancel-in-progress: true
jobs:
  lint:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - run: echo ok
""",
    )
    observer = generate(Feature.OBSERVER, root=tmp_path, sticky=True)
    _write(tmp_path, ".github/workflows/observe-ci.yml", observer.content)

    assert doctor.main(["--root", str(tmp_path), *flags]) == expected_exit
    capsys.readouterr()


def test_doctor_fail_on_high_and_stale_reviews_and_usage_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """INVARIANT I3: `--fail-on high` exits 1 on high findings; `--fail-on-stale-reviews` exits 1 on stale entries."""
    _clean_workflow(tmp_path, with_observer=False)  # Triggers high-priority `reporting` finding
    assert doctor.main(["--root", str(tmp_path), "--fail-on", "high"]) == 1
    capsys.readouterr()

    # Now make the repo clean of findings, but add a stale entry in `.github/ci-esta-reviewed.yaml`.
    observer = generate(Feature.OBSERVER, root=tmp_path, sticky=True)
    _write(tmp_path, ".github/workflows/observe-ci.yml", observer.content)
    _write(
        tmp_path,
        ".github/ci-esta-reviewed.yaml",
        """reviewed:
  - suggestion: reporting
    evidence: .github/workflows/ci.yml
    reason: Previously reviewed before observer was added.
""",
    )
    report = diagnose(tmp_path)
    assert report.findings == []
    assert report.stale_review_count == 1
    assert doctor.main(["--root", str(tmp_path), "--fail-on", "high"]) == 0
    capsys.readouterr()
    assert doctor.main(["--root", str(tmp_path), "--fail-on-stale-reviews"]) == 1
    rendered = capsys.readouterr().out
    assert "Stale reviews: 1" in rendered

    # Invalid `--fail-on` choice exits 2.
    with pytest.raises(SystemExit) as stopped:
        doctor.main(["--root", str(tmp_path), "--fail-on", "critical"])
    assert stopped.value.code == 2

    # Operational error exits 2 even when `--fail-on high` is set.
    bad = tmp_path / "broken.jsonl"
    bad.write_text("not-json\n", encoding="utf-8")
    assert doctor.main(["--root", str(tmp_path), "--history", str(bad), "--fail-on", "high"]) == 2
    capsys.readouterr()


def test_doctor_tip_uses_valid_runners_since_14d_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Tip must never suggest mutually exclusive `--steps --runners`; suggest `--runners --since 14d`."""
    _clean_workflow(tmp_path, with_observer=False)
    assert cli_main(["doctor", "--root", str(tmp_path)]) == 0
    rendered = capsys.readouterr().out
    assert "--runners --since 14d" in rendered
    assert "--steps --runners" not in rendered


@pytest.mark.parametrize(
    "step_specs, job_count, expected_ids",
    [
        # Container init: 14s median (below 15s) across 10 jobs = 140s total -> does NOT fire.
        ([("Initialize containers", int(CONTAINER_INIT_MIN_MEDIAN_SECONDS) - 1), ("Run pytest", 200)], 10, set()),
        # Container init: 15s median (at 15s) across 8 jobs = 120s total (at 120s) -> fires.
        (
            [("Initialize containers", int(CONTAINER_INIT_MIN_MEDIAN_SECONDS)), ("Run pytest", 200)],
            int(CONTAINER_INIT_MIN_TOTAL_SECONDS // CONTAINER_INIT_MIN_MEDIAN_SECONDS),
            {"container-init-overhead"},
        ),
        # Cache overhead: 179s total (below 180s) at 50% share -> does NOT fire.
        ([("Run actions/cache@v4", int(CACHE_OVERHEAD_MIN_TOTAL_SECONDS) - 1), ("Run pytest", 180)], 1, set()),
        # Cache overhead: 180s total (at 180s) at 20% share (180 / 900) -> fires.
        ([("Run actions/cache@v4", int(CACHE_OVERHEAD_MIN_TOTAL_SECONDS)), ("Run pytest", 720)], 1, {"cache-overhead"}),
        # Setup dominated: 50/50 tie (300s setup vs 300s tests) -> tests is NOT a minority, does NOT fire.
        (
            [
                ("Run actions/checkout@v7", int(SETUP_DOMINATED_MIN_TOTAL_SECONDS)),
                ("Run pytest", int(SETUP_DOMINATED_MIN_TOTAL_SECONDS)),
            ],
            1,
            set(),
        ),
        # Setup dominated: 300s setup vs 299s tests (50.08% share, tests < setup) -> fires.
        (
            [
                ("Run actions/checkout@v7", int(SETUP_DOMINATED_MIN_TOTAL_SECONDS)),
                ("Run pytest", int(SETUP_DOMINATED_MIN_TOTAL_SECONDS) - 1),
            ],
            1,
            {"setup-dominated-ci"},
        ),
    ],
    ids=[
        "container-below-median",
        "container-at-threshold",
        "cache-below-total",
        "cache-at-threshold",
        "setup-tie-not-dominated",
        "setup-at-threshold",
    ],
)
def test_step_breakdown_finding_threshold_boundaries(
    step_specs: list[tuple[str, int]], job_count: int, expected_ids: set[str]
) -> None:
    """INVARIANT I3: Intra-job findings respect exact module threshold constants at boundaries."""
    total_job_s = sum(sec for _, sec in step_specs)
    lines = [
        RunLineV1.model_validate(
            run(
                700 + idx,
                "pull_request",
                f"b-{idx}",
                f"{idx + 50:040x}",
                at("10:00", day=(idx % 20) + 1),
                job(
                    at("10:01", day=(idx % 20) + 1),
                    at("10:01", day=(idx % 20) + 1) + timedelta(seconds=total_job_s),
                    "tests",
                    steps=[step(name, sec) for name, sec in step_specs],
                ),
            )
        )
        for idx in range(job_count)
    ]
    breakdown = analyze_step_breakdown(lines)
    assert breakdown is not None
    assert {item.id for item in breakdown.findings} == expected_ids


def test_doctor_ignore_suppresses_measured_step_finding_and_updates_fail_on(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """INVARIANT I3: `--ignore` filters measured step findings before `--fail-on` evaluation."""
    _clean_workflow(tmp_path, with_observer=True)
    history_path = tmp_path / "container.jsonl"
    save(
        history_path,
        [
            run(
                800 + idx,
                "pull_request",
                f"c-{idx}",
                f"{idx + 80:040x}",
                at("10:00", day=idx + 1),
                job(
                    at("10:01", day=idx + 1),
                    at("10:05", day=idx + 1),
                    "tests",
                    steps=[step("Initialize containers", 20), step("Run pytest", 220)],
                ),
            )
            for idx in range(6)
        ],
    )
    assert doctor.main(["--root", str(tmp_path), "--history", str(history_path), "--fail-on", "high"]) == 1
    capsys.readouterr()
    assert (
        doctor.main(
            [
                "--root",
                str(tmp_path),
                "--history",
                str(history_path),
                "--ignore",
                "container-init-overhead",
                "--fail-on",
                "high",
            ]
        )
        == 0
    )
    capsys.readouterr()
