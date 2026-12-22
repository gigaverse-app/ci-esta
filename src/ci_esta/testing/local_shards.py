"""
Run independent shard commands concurrently inside one CI runner.
"""

from __future__ import annotations

import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from pydantic import Field, FiniteFloat, TypeAdapter, ValidationError

from ci_esta.measurements import (
    SHARD_EVIDENCE_ENV,
    MeasurementIdentity,
    OperationMarker,
    ShardInterval,
    ShardPoolMeasurement,
    ShardPytestProof,
    WorkloadActivity,
    format_operation_marker,
)
from ci_esta.testing.cpu_placement import plan_shard_cpus
from ci_esta.testing.runner_pools import ShardRange
from ci_esta.testing.shard_parts import SHARD_ARGUMENTS_ENV

CPU_PLAN_NAME = "ci-esta-cpu.json"


def _consume_shard_pytest_seconds(path: Path) -> float | None:
    try:
        if not path.is_file():
            return None
        lines = [line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
        if not lines:
            return None
        total = 0.0
        for line in lines:
            total += ShardPytestProof.model_validate_json(line).session_seconds
        return round(total, 6)
    except (OSError, UnicodeError, ValidationError):
        return None
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


class LocalShardRunConfig(ShardRange):
    """
    Validated local shard process configuration.
    """

    command: list[str] = Field(min_length=1)
    log_dir: Path
    adaptive_cpus: bool = True
    cpu_budget: int | None = Field(default=None, ge=1)
    cpu_plan: Path | None = None
    plan_dir: Path = Path("splits")
    environment: dict[str, str] = Field(default_factory=dict)
    success_tail_lines: int = Field(default=20, ge=0)
    failure_tail_lines: int = Field(default=200, ge=0)
    progress_interval_seconds: float = Field(default=60, gt=0)

    def cpu_weights(self) -> list[float]:
        """Bad timing hints must never suppress a test or prevent it running."""
        if not self.adaptive_cpus:
            return []
        path = self.cpu_plan or self.plan_dir / CPU_PLAN_NAME
        if self.cpu_plan is None and not path.exists():
            # Shards supplied directly, without a planner, start at equal priority.
            return [1.0] * self.shard_count
        try:
            weights = TypeAdapter(list[FiniteFloat]).validate_json(path.read_bytes(), strict=True)
            if len(weights) == self.shard_count and all(weight >= 0 for weight in weights):
                return weights
        except (OSError, ValidationError):
            pass
        print("Ignoring missing or invalid CPU plan. Using one CPU per shard.", flush=True)
        return []


def _tail(path: Path, line_count: int) -> str:
    if line_count == 0:
        return ""
    return "".join(path.read_text(errors="replace").splitlines(keepends=True)[-line_count:])


def _report(config: LocalShardRunConfig, shard_index: int, status: str, tail_lines: int) -> None:
    print(f"Shard {shard_index}/{config.shard_count} {status}", flush=True)
    tail = _tail(config.log_dir / f"group-{shard_index}.log", tail_lines)
    if tail:
        print(tail, end="" if tail.endswith("\n") else "\n", flush=True)


def _wait_for_shards(
    config: LocalShardRunConfig, processes: list[tuple[int, subprocess.Popen[bytes]]],
    origin: float, starts: dict[int, float], intervals: list[ShardInterval],
    proof_paths: dict[int, Path],
) -> int:
    pending = dict(processes)
    failed = False
    next_progress = time.monotonic() + config.progress_interval_seconds
    while pending:
        for shard_index, process in list(pending.items()):
            return_code = process.poll()
            if return_code is None:
                continue
            end = time.monotonic() - origin
            pytest_seconds = _consume_shard_pytest_seconds(proof_paths[shard_index])
            intervals.append(ShardInterval(
                index=shard_index, start_seconds=starts[shard_index],
                end_seconds=end, exit_code=return_code,
                pytest_seconds=pytest_seconds,
            ))
            passed = return_code == 0
            failed = failed or not passed
            status = "passed" if passed else f"failed (exit {return_code})"
            _report(config, shard_index, status, config.success_tail_lines if passed else config.failure_tail_lines)
            del pending[shard_index]
        if pending:
            if time.monotonic() >= next_progress:
                for shard_index in pending:
                    _report(config, shard_index, "still running", config.failure_tail_lines)
                next_progress = time.monotonic() + config.progress_interval_seconds
            time.sleep(min(0.1, config.progress_interval_seconds))
    return int(failed)


def _write_measurements(
    config: LocalShardRunConfig,
    intervals: list[ShardInterval],
    started_at: datetime,
    completed_at: datetime,
) -> None:
    """Best effort telemetry never changes the child-process verdict."""
    try:
        identity = MeasurementIdentity.from_environment()
        if completed_at < started_at:
            completed_at = started_at
        # INVARIANT: a shard pool proves pytest only when every executed shard emitted
        # session evidence. PYTEST_ADDOPTS can turn a direct invocation into collection only.
        all_proved_pytest = bool(intervals) and all(shard.pytest_seconds is not None for shard in intervals)
        activity = (
            WorkloadActivity.PYTEST
            if all_proved_pytest
            else WorkloadActivity.SHARD_PROCESSES
        )
        job = os.environ.get("GITHUB_JOB") or None
        runner_name = os.environ.get("RUNNER_NAME") or None
        measurement = ShardPoolMeasurement(
            **identity.model_dump(),
            pool=f"{os.environ.get('GITHUB_JOB', 'local')}:{min(config.shard_indices)}-{max(config.shard_indices)}",
            job=job,
            runner_name=runner_name,
            started_at=started_at,
            completed_at=completed_at,
            activity=activity,
            configured_shards=config.shard_count, cpu_count=os.cpu_count(), shards=intervals,
        )
        (config.log_dir / "ci-esta-shards.json").write_text(measurement.model_dump_json(indent=2) + "\n", encoding="utf-8")
        if os.environ.get("GITHUB_ACTIONS") == "true":
            marker = OperationMarker(
                **identity.model_dump(),
                activity=activity,
                producer="run-local",
                job=job,
                runner_name=runner_name,
                scope=measurement.pool,
                started_at=started_at,
                completed_at=completed_at,
                duration_seconds=round(measurement.wall_seconds, 6),
                outcome="passed" if all(shard.exit_code == 0 for shard in intervals) else "failed",
            )
            print(format_operation_marker(marker), flush=True)
    except Exception as error:
        print(f"::warning::Shard measurements unavailable: {error}", flush=True)


def run_local_shards(config: LocalShardRunConfig) -> int:
    """
    Run every configured shard, preserve every log, and aggregate status.
    """
    config.log_dir.mkdir(parents=True, exist_ok=True)
    processes: list[tuple[int, subprocess.Popen[bytes]]] = []
    started_at = datetime.now(timezone.utc)
    origin = time.monotonic()
    starts: dict[int, float] = {}
    proof_paths: dict[int, Path] = {}
    intervals: list[ShardInterval] = []
    # Choose affinity once for the whole pool. Advisory: a shard command
    # pins itself (taskset) only if it reads CI_ESTA_SHARD_CPU.
    cpus = plan_shard_cpus(list(config.shard_indices), cpu_budget=config.cpu_budget, weights=config.cpu_weights())
    if cpus:
        print("Shard CPUs: " + " ".join(f"{shard}:{cpu}" for shard, cpu in sorted(cpus.items())), flush=True)
    try:
        for shard_index in config.shard_indices:
            log_path = config.log_dir / f"group-{shard_index}.log"
            # Scope proof to this invocation, even if a wrapper changes its working directory.
            proof_paths[shard_index] = config.log_dir.absolute() / f".ci-esta-shard-evidence-{uuid4().hex}.jsonl"
            environment = {
                **os.environ,
                **config.environment,
                "GV_PYTEST_SHARD_INDEX": str(shard_index),
                "GV_PYTEST_SHARD_COUNT": str(config.shard_count),
                SHARD_EVIDENCE_ENV: str(proof_paths[shard_index]),
            }
            # A command that ignores these would run the divided file whole. The completion plugin compares.
            arguments = config.plan_dir / f"group-{shard_index}.args"
            environment.pop(SHARD_ARGUMENTS_ENV, None)
            if arguments.exists():
                environment[SHARD_ARGUMENTS_ENV] = arguments.read_text(encoding="utf-8")
            if shard_index in cpus:
                environment["CI_ESTA_SHARD_CPU"] = str(cpus[shard_index])
            with log_path.open("wb") as log:
                starts[shard_index] = time.monotonic() - origin
                process = subprocess.Popen(
                    config.command,
                    env=environment,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                )
            processes.append((shard_index, process))

        result = _wait_for_shards(config, processes, origin, starts, intervals, proof_paths)
        _write_measurements(config, intervals, started_at, datetime.now(timezone.utc))
        return result
    except BaseException:
        for _, process in processes:
            if process.poll() is None:
                process.terminate()
        for _, process in processes:
            process.wait()
        for path in proof_paths.values():
            _consume_shard_pytest_seconds(path)
        raise
