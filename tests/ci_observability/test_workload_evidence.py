"""Real producer execution and counterexample tests for scoped workload evidence."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from ci_esta.ci_observability.efficiency import collect_measurements
from ci_esta.ci_observability.github import GitHubActionsClient
from ci_esta.ci_observability.models import (
    GitHubJobV1,
    GitHubRunV1,
    GitHubStepV1,
    RunnerCpuAllocation,
)
from ci_esta.ci_observability.report import build_report
from ci_esta.ci_observability.workload import (
    EvidenceScope,
    EvidenceSource,
    interpret_workloads,
    parse_operation_markers,
    with_operation_markers,
)
from ci_esta.measurements import (
    CacheMeasurement,
    CacheOperationMeasurement,
    OperationMarker,
    ShardInterval,
    ShardPoolMeasurement,
    WorkloadActivity,
    format_operation_marker,
)
from ci_esta.testing.local_shards import LocalShardRunConfig, run_local_shards
from tests.ci_observability.builders import artifact

ROOT = Path(__file__).resolve().parents[2]
RECORD_SCRIPT = ROOT / "scripts/ci/record_measurement.py"
ENV_CACHE_SCRIPT = ROOT / "scripts/ci/environment_cache.py"
WORKLOAD_MODULE = ROOT / "src/ci_esta/ci_observability/workload.py"
RUNNER_PYTHON = (3, 12)
RUN_ID = 431
RUN_ATTEMPT = 2
HEAD_SHA = "a" * 40
MERGE_SHA = "b" * 40
BASE_TIME = datetime(2026, 12, 21, 10, 0, 0, tzinfo=timezone.utc)


def _ts(offset_seconds: float) -> datetime:
    return BASE_TIME + timedelta(seconds=offset_seconds)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _log_line(logged_at: datetime, marker: OperationMarker) -> str:
    return f"{_iso(logged_at)} {format_operation_marker(marker)}"


def _step(number: int, name: str, start: float, end: float, *, conclusion: str = "success") -> GitHubStepV1:
    return GitHubStepV1(
        number=number,
        name=name,
        status="completed",
        conclusion=conclusion,
        started_at=_ts(start),
        completed_at=_ts(end),
    )


def _job(
    job_id: int,
    name: str,
    *,
    run_attempt: int = RUN_ATTEMPT,
    runner_name: str | None = "runner-matrix-a",
    start: float = 0,
    end: float = 120,
    steps: list[GitHubStepV1] | None = None,
    conclusion: str = "success",
    source_run_id: int | None = None,
) -> GitHubJobV1:
    return GitHubJobV1(
        id=job_id,
        name=name,
        run_attempt=run_attempt,
        source_run_id=source_run_id,
        status="completed",
        conclusion=conclusion,
        started_at=_ts(start),
        completed_at=_ts(end),
        runner_name=runner_name,
        steps=steps or [],
    )


def _report_with(
    jobs: list[GitHubJobV1],
    *,
    billing_jobs: list[GitHubJobV1] | None = None,
    measurements: list[object] | None = None,
    extensions: dict[str, object] | None = None,
    run_attempt: int = RUN_ATTEMPT,
):
    run = GitHubRunV1(
        id=RUN_ID,
        name="CI",
        run_attempt=run_attempt,
        head_sha=HEAD_SHA,
        status="completed",
        created_at=BASE_TIME,
        run_started_at=BASE_TIME,
    )
    built = build_report(
        repository="example-org/example-repo",
        pull_request_number=7,
        run=run,
        latest_jobs=jobs,
        billing_jobs=billing_jobs if billing_jobs is not None else jobs,
        commit_statuses=[],
        gate_selectors=[],
        observed_at=_ts(120),
        extensions=extensions,
    )
    return built.model_copy(update={"measurements": measurements or []})


def _collect_single(upload_name: str, payload: bytes, jobs: list[GitHubJobV1]):
    upload = artifact(1, RUN_ID).model_copy(update={"name": upload_name})

    class _FakeAPI(GitHubActionsClient):
        def __init__(self) -> None:
            pass

        def list_artifacts(self, name, run_id):
            assert name is None and run_id == RUN_ID
            return [upload]

        def read_single_file_artifact(self, artifact_id: int) -> bytes:
            assert artifact_id == 1
            return payload

    run = GitHubRunV1(
        id=RUN_ID,
        name="CI",
        run_attempt=RUN_ATTEMPT,
        head_sha=HEAD_SHA,
        status="completed",
        created_at=BASE_TIME,
    )
    return collect_measurements(_FakeAPI(), run, jobs)


def test_real_uv_setup_scripts_bind_to_matrix_job_and_renamed_step_without_double_counting(tmp_path: Path) -> None:
    """INVARIANT: setup-cached-uv artifacts and log markers bind by runner/window without regex guessing."""
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"head": {"sha": HEAD_SHA}}}), encoding="utf-8")
    id_out = tmp_path / "identity-outputs"
    subprocess.run(
        [sys.executable, str(ENV_CACHE_SCRIPT), "identity"],
        check=True,
        env={
            **os.environ,
            "GITHUB_OUTPUT": str(id_out),
            "CACHE_WORKING_DIRECTORY": str(tmp_path),
            "CACHE_MANIFESTS": "manifest-digest",
            "CACHE_SYNC_ARGS": "",
            "CACHE_VARIANT": "linux-x64-0.11.19",
        },
    )
    id_values = dict(line.split("=", 1) for line in id_out.read_text(encoding="utf-8").splitlines())
    started_at = datetime.fromisoformat(id_values["started-at"].replace("Z", "+00:00"))

    rec_out = tmp_path / "record-outputs"
    completed = subprocess.run(
        [sys.executable, str(RECORD_SCRIPT), "cache"],
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GITHUB_EVENT_PATH": str(event),
            "GITHUB_SHA": MERGE_SHA,
            "GITHUB_RUN_ID": str(RUN_ID),
            "GITHUB_RUN_ATTEMPT": str(RUN_ATTEMPT),
            "GITHUB_JOB": "tests",
            "RUNNER_NAME": "runner-matrix-a",
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_OUTPUT": str(rec_out),
            "MEASUREMENT_SCOPE": f".:{id_values['key']}",
            "MEASUREMENT_STARTED_AT": id_values["started-at"],
            "MEASUREMENT_ACTIVITY": WorkloadActivity.DEPENDENCY_SETUP.value,
            "MEASUREMENT_PRODUCER": "setup-cached-uv",
            "CACHE_ENABLED": "true",
            "CACHE_HIT": "true",
            "CACHE_USABLE": "true",
            "CACHE_RESTORE_OUTCOME": "success",
            "CACHE_SYNC_SECONDS": "1.25",
        },
    )
    rec_values = dict(line.split("=", 1) for line in rec_out.read_text(encoding="utf-8").splitlines())
    payload = Path(rec_values["measurement-path"]).read_bytes()
    measured_at = datetime.now(timezone.utc)

    # Real GitHub step timestamps truncate to whole seconds; the step name has no 'uv'/'setup'/'cache'.
    step_start = started_at.replace(microsecond=0)
    step_end = max(step_start, measured_at.replace(microsecond=0))
    step = GitHubStepV1(
        number=2,
        name="Custom step Alpha",
        status="completed",
        conclusion="success",
        started_at=step_start,
        completed_at=step_end,
    )
    matrix_a = GitHubJobV1(
        id=101,
        name="Checks (py 3.14, shard 1-2)",
        run_attempt=RUN_ATTEMPT,
        status="completed",
        conclusion="success",
        started_at=step_start,
        completed_at=step_end + timedelta(seconds=10),
        runner_name="runner-matrix-a",
        steps=[step],
    )
    matrix_b = matrix_a.model_copy(update={"id": 102, "name": "Checks (py 3.14, shard 3-4)", "runner_name": "runner-matrix-b"})

    records, errors = _collect_single(rec_values["measurement-name"], payload, [matrix_a, matrix_b])
    assert errors == [] and len(records) == 1
    assert isinstance(records[0], CacheMeasurement)
    assert records[0].runner_name == "runner-matrix-a"
    assert records[0].activity == WorkloadActivity.DEPENDENCY_SETUP

    report = _report_with([matrix_a, matrix_b], measurements=records)
    # 1) Artifact-only path (zero log reads) binds via runner_name + timestamp window.
    artifact_only = interpret_workloads(report)
    assert artifact_only.run_scoped_operations == []
    assert artifact_only.jobs[102].steps == []
    assert len(artifact_only.jobs[101].steps) == 1
    step_workload = artifact_only.jobs[101].steps[0]
    assert step_workload.step_name == "Custom step Alpha"
    assert step_workload.activity == WorkloadActivity.DEPENDENCY_SETUP
    assert step_workload.operations[0].sync_seconds == 1.25

    # 2) Passing the already-read job log with the emitted marker deduplicates cleanly (still 1 operation).
    stamped_log = "\n".join(f"{_iso(measured_at)} {line}" for line in completed.stdout.splitlines())
    assert len(parse_operation_markers(stamped_log)) == 1
    combined = interpret_workloads(report, job_logs={101: stamped_log})
    assert len(combined.jobs[101].steps) == 1
    assert len(combined.jobs[101].steps[0].operations) == 1
    assert combined.jobs[101].steps[0].operations[0].source == EvidenceSource.CACHE_MEASUREMENT


def test_real_run_local_wrapper_proves_pytest_and_separates_shard_wall_from_pytest_session(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INVARIANT: a shell/script wrapper proves pytest only via real pytest provenance, keeping walls separate."""
    (tmp_path / "test_sample.py").write_text("def test_ok(): assert True\n", encoding="utf-8")
    wrapper = tmp_path / "custom_wrapper.py"
    wrapper.write_text(
        "\n".join(
            (
                "import os, subprocess, sys, time",
                "time.sleep(0.15)",
                "env = {**os.environ, 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1'}",
                "cmd = [sys.executable, '-m', 'pytest', '-p', 'ci_esta.testing.pytest_provenance', '-q', 'test_sample.py']",
                "raise SystemExit(subprocess.run(cmd, cwd=os.environ['WORK_DIR'], env=env).returncode)",
            )
        )
        + "\n",
        encoding="utf-8",
    )
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"head": {"sha": HEAD_SHA}}}), encoding="utf-8")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", str(RUN_ID))
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", str(RUN_ATTEMPT))
    monkeypatch.setenv("GITHUB_SHA", MERGE_SHA)
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_JOB", "tests")
    monkeypatch.setenv("RUNNER_NAME", "runner-matrix-a")

    log_dir = tmp_path / "shard-logs"
    result = run_local_shards(
        LocalShardRunConfig(
            shard_count=2,
            command=[sys.executable, str(wrapper)],
            log_dir=log_dir,
            environment={"WORK_DIR": str(tmp_path), "PYTHONPATH": str(ROOT / "src")},
        )
    )
    assert result == 0
    # Temp per-shard proof files must not pollute log_dir.
    assert list(log_dir.glob(".ci-esta-shard-evidence-*")) == []

    measurement = ShardPoolMeasurement.model_validate_json((log_dir / "ci-esta-shards.json").read_bytes())
    assert measurement.activity == WorkloadActivity.PYTEST
    assert measurement.runner_name == "runner-matrix-a"
    assert measurement.started_at is not None and measurement.completed_at is not None
    assert all(shard.pytest_seconds is not None for shard in measurement.shards)

    step_start = measurement.started_at.replace(microsecond=0)
    step_end = measurement.completed_at.replace(microsecond=0)
    job = GitHubJobV1(
        id=201,
        name="Matrix Worker 1",
        run_attempt=RUN_ATTEMPT,
        status="completed",
        conclusion="success",
        started_at=step_start,
        completed_at=step_end + timedelta(seconds=5),
        runner_name="runner-matrix-a",
        steps=[
            GitHubStepV1(
                number=3,
                name="Custom step Beta",
                status="completed",
                conclusion="success",
                started_at=step_start,
                completed_at=step_end,
            )
        ],
    )
    report = _report_with([job], measurements=[measurement])
    evidence = interpret_workloads(report)
    assert evidence.run_scoped_operations == []
    step_workload = evidence.jobs[201].steps[0]
    assert step_workload.step_name == "Custom step Beta"
    assert step_workload.activity == WorkloadActivity.PYTEST
    op = step_workload.operations[0]
    assert op.shard_wall_seconds == round(measurement.wall_seconds, 6)
    assert op.pytest_session_seconds is not None and op.pytest_session_seconds >= 0
    # Shard pool wall must never be reported as tests-only wall.
    assert op.pytest_wall_seconds is None


@pytest.mark.parametrize(
    "case",
    ["arbitrary-script", "word-pytest-in-arg", "collect-only", "collect-only-env", "mixed-pool"],
)
def test_run_local_arbitrary_and_mixed_commands_never_claim_pytest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """INVARIANT: run-local proves only shard_processes unless every shard proved real pytest execution."""
    (tmp_path / "test_one.py").write_text("def test_one(): assert True\n", encoding="utf-8")
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"head": {"sha": HEAD_SHA}}}), encoding="utf-8")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", str(RUN_ID))
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", str(RUN_ATTEMPT))
    monkeypatch.setenv("GITHUB_SHA", HEAD_SHA)
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_JOB", "worker")
    monkeypatch.setenv("RUNNER_NAME", "runner-arb")

    monkeypatch.setenv("PYTEST_ADDOPTS", f'--rootdir="{tmp_path}"')
    if case == "arbitrary-script":
        script = tmp_path / "work.py"
        script.write_text("print('doing arbitrary work')\n", encoding="utf-8")
        command = [sys.executable, str(script)]
    elif case == "word-pytest-in-arg":
        command = [sys.executable, "-c", "print('pytest')"]
    elif case == "collect-only-env":
        monkeypatch.setenv("PYTEST_ADDOPTS", f'--rootdir="{tmp_path}" --collect-only')
        command = [sys.executable, "-m", "pytest", "-p", "ci_esta.testing.pytest_provenance", "-q", str(tmp_path / "test_one.py")]
    elif case == "collect-only":
        command = [sys.executable, "-m", "pytest", "-p", "ci_esta.testing.pytest_provenance", "--collect-only", "-q", str(tmp_path / "test_one.py")]
    else:
        script = tmp_path / "mixed.py"
        script.write_text(
            "\n".join(
                (
                    "import os, subprocess, sys",
                    "if os.environ['GV_PYTEST_SHARD_INDEX'] == '1':",
                    "    env = {**os.environ, 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1'}",
                    f"    raise SystemExit(subprocess.run([sys.executable, '-m', 'pytest', '-p', 'ci_esta.testing.pytest_provenance', '-q', {str(tmp_path / 'test_one.py')!r}], env=env).returncode)",
                    "print('non-pytest shard')",
                )
            )
            + "\n",
            encoding="utf-8",
        )
        command = [sys.executable, str(script)]

    log_dir = tmp_path / "logs"
    rc = run_local_shards(
        LocalShardRunConfig(
            shard_count=2,
            command=command,
            log_dir=log_dir,
            environment={"PYTHONPATH": str(ROOT / "src"), "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        )
    )
    assert rc == 0
    measurement = ShardPoolMeasurement.model_validate_json((log_dir / "ci-esta-shards.json").read_bytes())
    assert measurement.activity == WorkloadActivity.SHARD_PROCESSES
    if case == "mixed-pool":
        by_index = {shard.index: shard.pytest_seconds for shard in measurement.shards}
        assert by_index[1] is not None and by_index[2] is None

    evidence = interpret_workloads(_report_with([], measurements=[measurement]))
    assert len(evidence.run_scoped_operations) == 1
    op = evidence.run_scoped_operations[0]
    assert op.activity == WorkloadActivity.SHARD_PROCESSES
    assert op.pytest_session_seconds is None
    assert op.pytest_wall_seconds is None


@pytest.mark.parametrize(
    ("test_body", "extra_args", "expected_rc", "expected_outcome"),
    [
        ("def test_pass(): assert True\n", [], 0, "passed"),
        ("def test_fail(): assert False\n", [], 1, "failed"),
        ("def test_pass(): assert True\n", ["--collect-only"], 0, None),
    ],
    ids=["passing", "failing", "collect-only"],
)
def test_standalone_pytest_emits_validated_log_marker_for_real_execution_only(
    tmp_path: Path, test_body: str, extra_args: list[str], expected_rc: int, expected_outcome: str | None
) -> None:
    """INVARIANT: standalone pytest provenance marks real test runs (pass/fail), never --collect-only."""
    (tmp_path / "test_case.py").write_text(test_body, encoding="utf-8")
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"head": {"sha": HEAD_SHA}}}), encoding="utf-8")
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT / "src"),
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        "GITHUB_ACTIONS": "true",
        "GITHUB_RUN_ID": str(RUN_ID),
        "GITHUB_RUN_ATTEMPT": str(RUN_ATTEMPT),
        "GITHUB_SHA": MERGE_SHA,
        "GITHUB_EVENT_PATH": str(event),
        "GITHUB_JOB": "unit",
        "RUNNER_NAME": "runner-standalone",
    }
    env.pop("CI_ESTA_SHARD_EVIDENCE_PATH", None)
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "ci_esta.testing.pytest_provenance", "-q", *extra_args, "test_case.py"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == expected_rc, completed.stdout + completed.stderr
    now = datetime.now(timezone.utc)
    stamped_log = "\n".join(f"{_iso(now)} {line}" for line in completed.stdout.splitlines())
    markers = parse_operation_markers(stamped_log)
    if expected_outcome is None:
        assert markers == []
        return
    assert len(markers) == 1
    _, marker = markers[0]
    assert marker.activity == WorkloadActivity.PYTEST
    assert marker.producer == "pytest"
    assert marker.outcome == expected_outcome
    assert marker.pytest_seconds is not None and marker.pytest_seconds >= 0

    step_start = marker.started_at.replace(microsecond=0)
    step_end = max(step_start, now.replace(microsecond=0))
    job = GitHubJobV1(
        id=301,
        name="Backend checks",
        run_attempt=RUN_ATTEMPT,
        status="completed",
        conclusion="success" if expected_rc == 0 else "failure",
        started_at=step_start,
        completed_at=step_end + timedelta(seconds=1),
        runner_name="runner-standalone",
        steps=[
            GitHubStepV1(
                number=1,
                name="Renamed step Gamma",
                status="completed",
                conclusion="success" if expected_rc == 0 else "failure",
                started_at=step_start,
                completed_at=step_end,
            )
        ],
    )
    report = _report_with([job])
    evidence = interpret_workloads(report, job_logs={301: stamped_log})
    captured = with_operation_markers(report, {301: parse_operation_markers("unrelated-log-line\n" + stamped_log)})
    snapshot = captured.model_dump_json()
    assert "unrelated-log-line" not in snapshot
    assert interpret_workloads(type(report).model_validate_json(snapshot)) == evidence
    assert len(evidence.jobs[301].steps) == 1
    step_workload = evidence.jobs[301].steps[0]
    assert step_workload.step_name == "Renamed step Gamma"
    assert step_workload.activity == WorkloadActivity.PYTEST
    assert step_workload.operations[0].pytest_wall_seconds == marker.pytest_seconds


def test_mixed_step_preserves_original_name_unattributed_time_and_never_assigns_cpu() -> None:
    """INVARIANT: mixed steps never collapse to one activity or pro-rate whole-job CPU to substeps."""
    mixed_step = _step(4, "Prepare and verify", 10, 100)  # 90s step wall
    job = _job(401, "All-in-one", runner_name="runner-mixed", start=0, end=120, steps=[mixed_step])
    report = _report_with([job])
    # Attach whole-job CPU allocation to verify workload models never copy or pro-rate it to steps.
    allocated_job = report.latest_attempt_jobs[0].model_copy(
        update={
            "cpu_allocation": RunnerCpuAllocation(
                pool="ubuntu-latest", cores=4, occupied_seconds=120, covered_seconds=120, used_core_seconds=240
            )
        }
    )
    report = report.model_copy(update={"latest_attempt_jobs": [allocated_job]})

    setup_marker = OperationMarker(
        run_id=RUN_ID,
        run_attempt=RUN_ATTEMPT,
        head_sha=HEAD_SHA,
        activity=WorkloadActivity.DEPENDENCY_SETUP,
        producer="setup-cached-uv",
        runner_name="runner-mixed",
        started_at=_ts(12),
        completed_at=_ts(32),  # 20s
        duration_seconds=20.0,
    )
    pytest_marker = OperationMarker(
        run_id=RUN_ID,
        run_attempt=RUN_ATTEMPT,
        head_sha=HEAD_SHA,
        activity=WorkloadActivity.PYTEST,
        producer="pytest",
        runner_name="runner-mixed",
        started_at=_ts(50),
        completed_at=_ts(90),  # 40s
        duration_seconds=40.0,
        pytest_seconds=40.0,
    )
    log = "\n".join((_log_line(_ts(32.1), setup_marker), _log_line(_ts(90.1), pytest_marker)))
    evidence = interpret_workloads(report, job_logs={401: log})
    assert len(evidence.jobs[401].steps) == 1
    step_workload = evidence.jobs[401].steps[0]
    assert step_workload.step_name == "Prepare and verify"
    assert step_workload.mixed is True
    assert step_workload.activity is None
    assert step_workload.activities == (WorkloadActivity.DEPENDENCY_SETUP, WorkloadActivity.PYTEST)
    assert step_workload.covered_seconds == 60.0
    assert step_workload.unattributed_seconds == 30.0
    assert "cpu_allocation" not in step_workload.model_dump()
    assert all("cpu_allocation" not in op.model_dump() for op in step_workload.operations)


def test_partial_single_activity_step_exposes_unattributed_time_separately_from_pytest_wall() -> None:
    """A 90s step running 20s of pytest retains 90s step wall, 20s pytest wall, and 70s unattributed."""
    job = _job(402, "Checks", runner_name="runner-partial", steps=[_step(1, "Run checks", 10, 100)])
    marker = OperationMarker(
        run_id=RUN_ID,
        run_attempt=RUN_ATTEMPT,
        head_sha=HEAD_SHA,
        activity=WorkloadActivity.PYTEST,
        producer="pytest",
        runner_name="runner-partial",
        started_at=_ts(70),
        completed_at=_ts(90),
        duration_seconds=20.0,
        pytest_seconds=20.0,
    )
    evidence = interpret_workloads(_report_with([job]), job_logs={402: _log_line(_ts(90.2), marker)})
    step_workload = evidence.jobs[402].steps[0]
    assert step_workload.wall_seconds == 90.0
    assert step_workload.covered_seconds == 20.0
    assert step_workload.unattributed_seconds == 70.0
    assert step_workload.operations[0].pytest_wall_seconds == 20.0


def test_retries_and_invalid_log_markers_never_bleed_across_attempts() -> None:
    """INVARIANT: attempt 1 and attempt 2 evidence never cross, even on a recycled runner name."""
    job_a1 = _job(501, "Tests", run_attempt=1, runner_name="persistent-1", start=0, end=40, steps=[_step(1, "Test", 5, 35)])
    job_a2 = _job(502, "Tests", run_attempt=2, runner_name="persistent-1", start=50, end=100, steps=[_step(1, "Test", 55, 95)])
    marker_a1 = OperationMarker(
        run_id=RUN_ID, run_attempt=1, head_sha=HEAD_SHA, activity=WorkloadActivity.PYTEST,
        producer="pytest", runner_name="persistent-1", started_at=_ts(10), completed_at=_ts(30), pytest_seconds=20.0,
    )
    marker_a2 = OperationMarker(
        run_id=RUN_ID, run_attempt=2, head_sha=HEAD_SHA, activity=WorkloadActivity.PYTEST,
        producer="pytest", runner_name="persistent-1", started_at=_ts(60), completed_at=_ts(80), pytest_seconds=20.0,
    )
    wrong_runner = marker_a2.model_copy(update={"runner_name": "other-runner"})
    wrong_sha = marker_a2.model_copy(update={"head_sha": MERGE_SHA})
    # Inject stale attempt-1, wrong-runner, and wrong-sha markers into attempt 2's log alongside the real one.
    log_a2 = "\n".join(
        (
            _log_line(_ts(30.1), marker_a1),
            _log_line(_ts(80.1), wrong_runner),
            _log_line(_ts(80.1), wrong_sha),
            _log_line(_ts(80.1), marker_a2),
            "2026-12-21T10:01:20Z [ci-esta-op] {not-json}",
            '2026-12-21T10:01:20Z [ci-esta-op] {"extra_field": 1}',
        )
    )
    log_a1 = _log_line(_ts(30.1), marker_a1)
    report = _report_with([job_a2], billing_jobs=[job_a1, job_a2])

    # Default view: current attempt only.
    latest = interpret_workloads(report, job_logs={501: log_a1, 502: log_a2})
    assert set(latest.jobs) == {502}
    assert len(latest.jobs[502].steps[0].operations) == 1
    assert latest.jobs[502].steps[0].operations[0].run_attempt == 2

    # All-attempts view: each attempt stays isolated to its exact job.
    all_attempts = interpret_workloads(report, job_logs={501: log_a1, 502: log_a2}, include_all_attempts=True)
    assert set(all_attempts.jobs) == {501, 502}
    assert all_attempts.jobs[501].steps[0].operations[0].run_attempt == 1
    assert all_attempts.jobs[502].steps[0].operations[0].run_attempt == 2


def test_ambiguous_pools_and_same_second_steps_stay_at_known_scope() -> None:
    """INVARIANT: ambiguous job or step associations never guess; evidence stays at run or job scope."""
    # Case 1: Two matrix jobs share GITHUB_JOB='tests'; legacy v1 pool has no runner_name -> stays RUN scope.
    matrix_1 = _job(601, "Tests (pool 1-2)", runner_name="runner-1")
    matrix_2 = _job(602, "Tests (pool 3-4)", runner_name="runner-2")
    legacy_pool = ShardPoolMeasurement(
        run_id=RUN_ID,
        run_attempt=RUN_ATTEMPT,
        head_sha=HEAD_SHA,
        pool="tests:1-2",
        configured_shards=4,
        shards=[ShardInterval(index=1, start_seconds=0, end_seconds=10, exit_code=0)],
    )
    # Case 2: Two jobs on a persistent runner without timestamps -> ambiguous runner_name -> stays RUN scope.
    persistent_1 = GitHubJobV1(id=603, name="Job A", run_attempt=RUN_ATTEMPT, status="completed", conclusion="success", runner_name="shared-box")
    persistent_2 = GitHubJobV1(id=604, name="Job B", run_attempt=RUN_ATTEMPT, status="completed", conclusion="success", runner_name="shared-box")
    ambiguous_cache = CacheMeasurement(
        run_id=RUN_ID, run_attempt=RUN_ATTEMPT, head_sha=HEAD_SHA,
        job="job", scope=".:k", outcome="hit", sync_seconds=1.0, runner_name="shared-box",
    )
    # Case 3: Two steps in the same second -> ambiguous step -> stays JOB scope.
    same_sec_job = _job(
        605,
        "Fast Job",
        runner_name="runner-fast",
        start=0,
        end=20,
        steps=[_step(1, "Step A", 5, 5), _step(2, "Step B", 5, 5)],
    )
    fast_cache = CacheMeasurement(
        run_id=RUN_ID,
        run_attempt=RUN_ATTEMPT,
        head_sha=HEAD_SHA,
        job="fast",
        scope=".:fast",
        outcome="hit",
        sync_seconds=0.2,
        runner_name="runner-fast",
        started_at=_ts(5.1),
        completed_at=_ts(5.4),
        activity=WorkloadActivity.DEPENDENCY_SETUP,
        producer="setup-cached-uv",
    )

    report = _report_with(
        [matrix_1, matrix_2, persistent_1, persistent_2, same_sec_job],
        measurements=[legacy_pool, ambiguous_cache, fast_cache],
    )
    evidence = interpret_workloads(report)

    assert len(evidence.run_scoped_operations) == 2
    assert {op.activity for op in evidence.run_scoped_operations} == {
        WorkloadActivity.SHARD_PROCESSES,
        WorkloadActivity.DEPENDENCY_SETUP,
    }
    assert all(op.scope == EvidenceScope.RUN and op.job_id is None for op in evidence.run_scoped_operations)
    assert evidence.jobs[601].steps == [] and evidence.jobs[601].job_scoped_operations == []
    assert evidence.jobs[602].steps == [] and evidence.jobs[602].job_scoped_operations == []
    assert evidence.jobs[605].steps == []
    assert len(evidence.jobs[605].job_scoped_operations) == 1
    assert evidence.jobs[605].job_scoped_operations[0].scope == EvidenceScope.JOB
    assert evidence.jobs[605].job_scoped_operations[0].activity == WorkloadActivity.DEPENDENCY_SETUP


def test_absent_evidence_never_guesses_from_step_or_job_names() -> None:
    """INVARIANT: suggestive job/step names without validated evidence produce zero operations."""
    job = _job(
        701,
        "Run pytest unit tests",
        steps=[
            _step(1, "Setup uv dependencies", 0, 10),
            _step(2, "Run pytest", 10, 50),
            _step(3, "Restore cache", 50, 55),
        ],
    )
    evidence = interpret_workloads(_report_with([job]))
    assert evidence.activities == ()
    assert evidence.run_scoped_operations == []
    assert evidence.jobs[701].steps == []
    assert evidence.jobs[701].job_scoped_operations == []
    assert evidence.jobs[701].activities == ()


def test_cache_operations_distinguish_bun_dependency_setup_from_generic_report_cache(tmp_path: Path) -> None:
    """Real record_measurement.py + legacy v1 records separate dependency setup from generic caches."""
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"head": {"sha": HEAD_SHA}}}), encoding="utf-8")
    out_path = tmp_path / "out"
    subprocess.run(
        [sys.executable, str(RECORD_SCRIPT), "cache-operation"],
        check=True,
        env={
            **os.environ,
            "GITHUB_EVENT_PATH": str(event),
            "GITHUB_SHA": HEAD_SHA,
            "GITHUB_RUN_ID": str(RUN_ID),
            "GITHUB_RUN_ATTEMPT": str(RUN_ATTEMPT),
            "GITHUB_JOB": "web",
            "RUNNER_NAME": "runner-web",
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_OUTPUT": str(out_path),
            "MEASUREMENT_SCOPE": "Custom JS deps",
            "MEASUREMENT_STARTED_AT": _iso(_ts(10.2)),
            "MEASUREMENT_COMPLETED_AT": _iso(_ts(18.8)),
            "MEASUREMENT_ACTIVITY": WorkloadActivity.DEPENDENCY_SETUP.value,
            "MEASUREMENT_PRODUCER": "setup-cached-bun",
            "CACHE_KIND": "download",
            "CACHE_RESTORE_OUTCOME": "success",
            "CACHE_HIT": "true",
            "CACHE_PRIMARY_KEY": "k",
            "CACHE_MATCHED_KEY": "k",
            "CACHE_RESTORE_SECONDS": "1.5",
            "CACHE_SYNC_SECONDS": "3.0",
            "CACHE_SYNC_OUTCOME": "success",
        },
    )
    recorded = dict(line.split("=", 1) for line in out_path.read_text(encoding="utf-8").splitlines())
    bun_measurement = CacheOperationMeasurement.model_validate_json(Path(recorded["measurement-path"]).read_bytes())

    # Generic build cache via report-cache (explicit restore_step + save_step, no sync_outcome).
    build_cache = CacheOperationMeasurement(
        run_id=RUN_ID,
        run_attempt=RUN_ATTEMPT,
        head_sha=HEAD_SHA,
        job="web",
        scope="Build artifacts",
        runner_name="runner-web",
        activity=WorkloadActivity.CACHE_OPERATION,
        producer="report-cache",
        cache_kind="build",
        outcome="exact-hit",
        restore_step="Restore dist",
        save_step="Save dist",
        restore_seconds=2.0,
        save_seconds=3.0,
    )
    # Legacy v1 setup-cached-bun without explicit activity/runner_name (only exact job name + sync_outcome).
    legacy_bun = CacheOperationMeasurement(
        run_id=RUN_ID,
        run_attempt=RUN_ATTEMPT,
        head_sha=HEAD_SHA,
        job="Legacy Web",
        scope="Renamed scope",
        cache_kind="download",
        outcome="miss",
        sync_seconds=4.0,
        sync_outcome="success",
    )

    web_job = _job(
        801,
        "Web CI (linux)",
        runner_name="runner-web",
        steps=[
            _step(1, "Custom Bun step", 10, 19),
            _step(2, "Restore dist", 20, 22),
            _step(3, "Save dist", 30, 33),
        ],
    )
    legacy_job = _job(802, "Legacy Web", runner_name="runner-legacy")
    report = _report_with([web_job, legacy_job], measurements=[bun_measurement, build_cache, legacy_bun])
    evidence = interpret_workloads(report)

    steps_by_num = {step.step_number: step for step in evidence.jobs[801].steps}
    assert steps_by_num[1].step_name == "Custom Bun step"
    assert steps_by_num[1].activity == WorkloadActivity.DEPENDENCY_SETUP
    assert steps_by_num[2].step_name == "Restore dist"
    assert steps_by_num[2].activity == WorkloadActivity.CACHE_OPERATION
    assert steps_by_num[2].operations[0].restore_seconds == 2.0
    assert steps_by_num[3].step_name == "Save dist"
    assert steps_by_num[3].activity == WorkloadActivity.CACHE_OPERATION
    assert steps_by_num[3].operations[0].save_seconds == 3.0

    assert len(evidence.jobs[802].job_scoped_operations) == 1
    assert evidence.jobs[802].job_scoped_operations[0].activity == WorkloadActivity.DEPENDENCY_SETUP


def test_junit_timings_remain_run_scoped_and_separate_from_shard_pool_wall() -> None:
    """JUnit aggregated timings stay at run scope and never overwrite shard pool wall."""
    pool = ShardPoolMeasurement(
        run_id=RUN_ID,
        run_attempt=RUN_ATTEMPT,
        head_sha=HEAD_SHA,
        pool="tests:1-2",
        runner_name="runner-t",
        started_at=_ts(10),
        completed_at=_ts(60),
        activity=WorkloadActivity.PYTEST,
        configured_shards=2,
        shards=[
            ShardInterval(index=1, start_seconds=0, end_seconds=50, exit_code=0, pytest_seconds=15.0),
            ShardInterval(index=2, start_seconds=0, end_seconds=40, exit_code=0, pytest_seconds=12.0),
        ],
    )
    job = _job(901, "Pytest pool", runner_name="runner-t", steps=[_step(1, "Run pool", 10, 60)])
    report = _report_with(
        [job],
        measurements=[pool],
        extensions={"pytest": {"shard_count": 2, "wall_seconds": 12.0, "total_test_seconds": 22.0}},
    )
    evidence = interpret_workloads(report)
    step_op = evidence.jobs[901].steps[0].operations[0]
    assert step_op.shard_wall_seconds == 50.0
    assert step_op.pytest_session_seconds == 27.0
    assert step_op.pytest_wall_seconds is None

    assert len(evidence.run_scoped_operations) == 1
    junit_op = evidence.run_scoped_operations[0]
    assert junit_op.source == EvidenceSource.PYTEST_TIMINGS
    assert junit_op.pytest_wall_seconds == 12.0
    assert junit_op.pytest_total_test_seconds == 22.0
    assert junit_op.shard_wall_seconds is None


def test_action_yaml_wiring_and_runner_python_compatibility() -> None:
    """Composite actions wire explicit activity/producer metadata and workload.py parses on Python 3.12."""
    ast.parse(WORKLOAD_MODULE.read_text(encoding="utf-8"), filename=str(WORKLOAD_MODULE), feature_version=RUNNER_PYTHON)

    uv = yaml.safe_load((ROOT / "actions/setup-cached-uv/action.yml").read_text(encoding="utf-8"))
    uv_step = next(s for s in uv["runs"]["steps"] if s.get("id") == "measurement")
    assert uv["inputs"]["job-name"]["default"] == "${{ github.job }}"
    assert uv_step["env"]["MEASUREMENT_ACTIVITY"] == WorkloadActivity.DEPENDENCY_SETUP.value
    assert uv_step["env"]["MEASUREMENT_PRODUCER"] == "setup-cached-uv"
    assert uv_step["env"]["MEASUREMENT_STARTED_AT"] == "${{ steps.identity.outputs.started-at }}"

    bun = yaml.safe_load((ROOT / "actions/setup-cached-bun/action.yml").read_text(encoding="utf-8"))
    bun_step = next(s for s in bun["runs"]["steps"] if s.get("id") == "measurement")
    assert bun_step["env"]["MEASUREMENT_ACTIVITY"] == WorkloadActivity.DEPENDENCY_SETUP.value
    assert bun_step["env"]["MEASUREMENT_PRODUCER"] == "setup-cached-bun"
    assert bun_step["env"]["MEASUREMENT_STARTED_AT"] == "${{ steps.identity.outputs.started-at }}"

    report_cache = yaml.safe_load((ROOT / "actions/report-cache/action.yml").read_text(encoding="utf-8"))
    rc_step = next(s for s in report_cache["runs"]["steps"] if s.get("id") == "measurement")
    assert rc_step["env"]["MEASUREMENT_ACTIVITY"] == WorkloadActivity.CACHE_OPERATION.value
    assert rc_step["env"]["MEASUREMENT_PRODUCER"] == "report-cache"


def test_overlapping_operations_inside_one_step_use_merged_interval_coverage() -> None:
    """Overlapping operations inside one step are merged, never summed past their actual span."""
    job = _job(950, "Overlap", runner_name="runner-ov", steps=[_step(1, "Combined", 0, 60)])
    first = OperationMarker(
        run_id=RUN_ID, run_attempt=RUN_ATTEMPT, head_sha=HEAD_SHA,
        activity=WorkloadActivity.DEPENDENCY_SETUP, producer="setup-cached-uv",
        runner_name="runner-ov", started_at=_ts(10), completed_at=_ts(30), duration_seconds=20.0,
    )
    second = OperationMarker(
        run_id=RUN_ID, run_attempt=RUN_ATTEMPT, head_sha=HEAD_SHA,
        activity=WorkloadActivity.PYTEST, producer="pytest",
        runner_name="runner-ov", started_at=_ts(20), completed_at=_ts(40), duration_seconds=20.0, pytest_seconds=20.0,
    )
    log = "\n".join((_log_line(_ts(30.1), first), _log_line(_ts(40.1), second)))
    evidence = interpret_workloads(_report_with([job]), job_logs={950: log})
    step_workload = evidence.jobs[950].steps[0]
    assert step_workload.mixed is True
    assert step_workload.covered_seconds == 30.0
    assert step_workload.unattributed_seconds == 30.0


def test_run_local_marker_and_artifact_deduplicate_without_double_counting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """When both ci-esta-shards.json and run-local's log marker are present, only one operation is emitted."""
    (tmp_path / "test_dedup.py").write_text("def test_ok(): assert True\n", encoding="utf-8")
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"head": {"sha": HEAD_SHA}}}), encoding="utf-8")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", str(RUN_ID))
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", str(RUN_ATTEMPT))
    monkeypatch.setenv("GITHUB_SHA", HEAD_SHA)
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_JOB", "tests")
    monkeypatch.setenv("RUNNER_NAME", "runner-dedup")

    log_dir = tmp_path / "logs"
    rc = run_local_shards(
        LocalShardRunConfig(
            shard_count=1,
            command=[
                sys.executable, "-m", "pytest", "-p", "ci_esta.testing.pytest_provenance",
                "-q", str(tmp_path / "test_dedup.py"),
            ],
            log_dir=log_dir,
            environment={"PYTHONPATH": str(ROOT / "src"), "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        )
    )
    assert rc == 0
    stdout = capsys.readouterr().out
    measurement = ShardPoolMeasurement.model_validate_json((log_dir / "ci-esta-shards.json").read_bytes())
    assert measurement.started_at is not None and measurement.completed_at is not None
    step_start = measurement.started_at.replace(microsecond=0)
    step_end = measurement.completed_at.replace(microsecond=0)
    job = GitHubJobV1(
        id=960, name="Tests (dedup)", run_attempt=RUN_ATTEMPT, status="completed", conclusion="success",
        started_at=step_start, completed_at=step_end + timedelta(seconds=1), runner_name="runner-dedup",
        steps=[GitHubStepV1(number=1, name="Sharded step", status="completed", conclusion="success",
                            started_at=step_start, completed_at=step_end)],
    )
    stamped_log = "\n".join(f"{_iso(measurement.completed_at)} {line}" for line in stdout.splitlines())
    evidence = interpret_workloads(_report_with([job], measurements=[measurement]), job_logs={960: stamped_log})
    assert len(evidence.jobs[960].steps) == 1
    assert len(evidence.jobs[960].steps[0].operations) == 1
    assert evidence.jobs[960].steps[0].operations[0].source == EvidenceSource.SHARD_MEASUREMENT


def test_run_local_wrapper_accumulates_multiple_sequential_pytest_sessions_in_one_shard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """INVARIANT: a shard wrapper invoking pytest multiple times retains every session's duration."""
    (tmp_path / "test_a.py").write_text("import time\ndef test_a(): time.sleep(0.12)\n", encoding="utf-8")
    (tmp_path / "test_b.py").write_text("import time\ndef test_b(): time.sleep(0.12)\n", encoding="utf-8")
    wrapper = tmp_path / "multi_pytest.py"
    wrapper.write_text(
        "\n".join(
            (
                "import os, subprocess, sys",
                "env = {**os.environ, 'PYTEST_DISABLE_PLUGIN_AUTOLOAD': '1'}",
                "for target in ('test_a.py', 'test_b.py'):",
                "    rc = subprocess.run([sys.executable, '-m', 'pytest', '-p', 'ci_esta.testing.pytest_provenance', '-q', target], cwd=os.environ['WORK_DIR'], env=env).returncode",
                "    if rc != 0:",
                "        raise SystemExit(rc)",
            )
        )
        + "\n",
        encoding="utf-8",
    )
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"head": {"sha": HEAD_SHA}}}), encoding="utf-8")
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_RUN_ID", str(RUN_ID))
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", str(RUN_ATTEMPT))
    monkeypatch.setenv("GITHUB_SHA", HEAD_SHA)
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.setenv("GITHUB_JOB", "tests")
    monkeypatch.setenv("RUNNER_NAME", "runner-multi")

    log_dir = tmp_path / "multi-logs"
    rc = run_local_shards(
        LocalShardRunConfig(
            shard_count=1,
            command=[sys.executable, str(wrapper)],
            log_dir=log_dir,
            environment={"WORK_DIR": str(tmp_path), "PYTHONPATH": str(ROOT / "src")},
        )
    )
    assert rc == 0
    measurement = ShardPoolMeasurement.model_validate_json((log_dir / "ci-esta-shards.json").read_bytes())
    assert measurement.activity == WorkloadActivity.PYTEST
    assert measurement.shards[0].pytest_seconds is not None
    # Both 0.12s test sessions must be accumulated (> 0.20s, not overwritten by the second 0.12s run).
    assert measurement.shards[0].pytest_seconds >= 0.20


@pytest.mark.parametrize(
    "kwargs",
    [
        {"started_at": datetime(2026, 12, 21, 10, 0, 0), "completed_at": _ts(5)},
        {"started_at": _ts(10), "completed_at": _ts(5)},
        {"activity": WorkloadActivity.DEPENDENCY_SETUP},
    ],
    ids=["naive-timestamp", "reversed-timestamps", "invalid-pool-activity"],
)
def test_measurement_contracts_reject_invalid_timestamps_and_pool_activities(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        ShardPoolMeasurement(
            run_id=RUN_ID,
            run_attempt=RUN_ATTEMPT,
            head_sha=HEAD_SHA,
            pool="tests:1-1",
            configured_shards=1,
            shards=[ShardInterval(index=1, start_seconds=0, end_seconds=1, exit_code=0)],
            **kwargs,
        )


def test_offset_required_for_activity_but_jog_accepts_implicit_utc() -> None:
    from ci_esta.timing import parse_iso_utc

    instant = datetime(2026, 12, 21, 12, tzinfo=timezone.utc)
    naive = "2026-12-21T12:00:00"
    assert parse_iso_utc(naive) is None
    assert parse_iso_utc(naive, assume_utc=True) == instant
    assert parse_iso_utc(naive + "Z") == parse_iso_utc("2026-12-21T14:00:00+02:00") == instant
    for invalid in ("", "invalid", None, 123):
        assert parse_iso_utc(invalid, assume_utc=True) is None
