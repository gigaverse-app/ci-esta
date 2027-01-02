"""Execute Cargo / cargo-nextest runs with conservative selection, canary batches, sharding, and doctests."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from ci_esta.ci_observability.work_selection import WorkDecisionV1, WorkExecutionV1, WorkSelectionV1
from ci_esta.github_outputs import append_outputs
from ci_esta.testing.cargo.graph import CargoRunner
from ci_esta.testing.cargo.models import BatchExecution, CargoExecution, CargoRunRequest
from ci_esta.testing.cargo.nextest import (
    NextestListResult,
    build_filterset,
    load_timing_costs,
    parse_nextest_junit,
    parse_test_list,
    plan_nextest_shards,
    resolve_junit_path,
    write_tool_config,
)
from ci_esta.testing.cargo.workspace import CargoWorkspace, load_workspace
from ci_esta.testing.native.models import ReportContext
from ci_esta.testing.native.report import report_context, work_selection_report, write_json
from ci_esta.testing.native.selection import admit_failed_tests, select_affected
from ci_esta.testing.persistence import write_atomic_text
from ci_esta.testing.timing_history import merge_observations
from ci_esta.testing.timing_store import TimingHistory, observation_stamp

_VERSION_RE = re.compile(r"\b(\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?)\b")


def _tool_version(command: list[str], cwd: Path, env: dict[str, str]) -> str:
    result = subprocess.run(command, cwd=cwd, env=env, check=True, capture_output=True, text=True)
    first_line = (result.stdout.strip().splitlines() or [""])[0]
    match = _VERSION_RE.search(first_line)
    return match.group(1) if match else first_line


def _archive_extract_dir(request: CargoRunRequest) -> Path:
    """Resolve the archive extraction directory, honoring explicit `extract_to` (e.g. workspace root)."""
    target = (
        request.extract_to.resolve()
        if request.extract_to is not None
        else (request.output_directory / "nextest-extracted").resolve()
    )
    target.mkdir(parents=True, exist_ok=True)
    return target


def _scope_args(
    request: CargoRunRequest,
    packages: list[str],
    *,
    full: bool,
    extract_dir: Path | None = None,
) -> list[str]:
    """Build Cargo/nextest scope arguments honoring Invariant I3 (compile scope & archive hygiene)."""
    if request.archive_file:
        resolved_extract = extract_dir if extract_dir is not None else _archive_extract_dir(request)
        # Invariant I3: archive mode must never pass Cargo build flags (-p, --workspace, --features, --manifest-path).
        # Pass --extract-overwrite alongside --extract-to so callers can extract into github.workspace (for
        # env!("CARGO_BIN_EXE_*") / insta env!("CARGO_MANIFEST_DIR") tests) or reuse nextest-extracted safely.
        return [
            "--archive-file",
            str(Path(request.archive_file).resolve()),
            "--workspace-remap",
            str(request.cwd.resolve()),
            "--extract-to",
            str(resolved_extract),
            "--extract-overwrite",
        ]
    args: list[str] = []
    if request.manifest_path != "Cargo.toml":
        args.extend(["--manifest-path", str((request.cwd / request.manifest_path).resolve())])
    if full or request.compile_scope == "workspace":
        args.append("--workspace")
    else:
        for pkg in sorted(set(packages)):
            args.extend(["-p", pkg])
    args.extend(request.cargo_args)
    return args


def _verify_batch_junit(
    junit_copy: Path,
    listed_by_file: dict[str, set[tuple[str, str]]],
    target_files: list[str],
    workspace: CargoWorkspace,
    status: int,
) -> tuple[list[str] | None, list[str] | None, dict[str, float]]:
    """Verify every matching non-ignored test appeared in JUnit (I4) and extract failures & durations."""
    parsed = parse_nextest_junit(junit_copy)
    if parsed is None:
        return None, None, {}
    observed, terminal_failures, case_durations = parsed
    executed_files = sorted(
        target_file
        for target_file in target_files
        if listed_by_file.get(target_file, set()).issubset(observed)
    )
    failed_set = {
        workspace.binary_to_file[bid]
        for bid, _name in terminal_failures
        if bid in workspace.binary_to_file
    }
    failed_files: list[str] | None = sorted(failed_set)
    # A non-zero exit whose JUnit names no failed target indicates a crash/compile/harness failure.
    if status and not failed_files:
        failed_files = None
    canonical_durations: dict[str, float] = {}
    for (bid, test_name), seconds in case_durations.items():
        target_file = workspace.binary_to_file.get(bid)
        if target_file is not None:
            canonical_durations[f"{target_file}::{test_name}"] = seconds
    return executed_files, failed_files, canonical_durations


def _nextest_list(
    request: CargoRunRequest,
    common: list[str],
    env: dict[str, str],
) -> tuple[NextestListResult | None, int, str | None]:
    proc = subprocess.run(
        ["cargo", "nextest", "list", "--message-format", "json", *common],
        cwd=request.cwd,
        env=env,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout).strip() or f"nextest list failed ({proc.returncode})"
        return None, proc.returncode if proc.returncode > 0 else 1, err
    return parse_test_list(proc.stdout), 0, None


def _prepare_batch_config(
    request: CargoRunRequest,
    workspace: CargoWorkspace,
    *,
    batch_name: str,
    profile_name: str,
    junit_relpath: str,
    target_files: list[str],
    full: bool,
    kind: str,
    explicit_filterset: str | None,
) -> Path:
    if explicit_filterset is not None:
        filterset: str | None = explicit_filterset
    elif full and kind != "previous-failures":
        filterset = None
    else:
        binaries = [workspace.file_to_target[f].binary_id for f in target_files if f in workspace.file_to_target]
        filterset = build_filterset([], full_binaries=binaries)
    return write_tool_config(
        request.output_directory / f"nextest-{batch_name}.toml",
        profile_name=profile_name,
        inherits=request.profile,
        filterset=filterset,
        junit_relpath=junit_relpath,
        repo=request.cwd,
    )


def _finalize_batch_run(
    request: CargoRunRequest,
    workspace: CargoWorkspace,
    *,
    listed: NextestListResult,
    listed_by_file: dict[str, set[tuple[str, str]]],
    target_files: list[str],
    common: list[str],
    batch_name: str,
    profile_name: str,
    junit_relpath: str,
    env: dict[str, str],
) -> tuple[int, str | None, list[str] | None, list[str] | None, dict[str, float]]:
    junit_candidates = [resolve_junit_path(request.cwd, listed.target_directory, profile_name, junit_relpath)]
    if listed.target_directory.resolve() != workspace.target_directory.resolve():
        # In archive mode with --workspace-remap, nextest list reports <extract_dir>/target
        # while nextest run writes JUnit under the remapped workspace's target/nextest store.
        junit_candidates.append(resolve_junit_path(request.cwd, workspace.target_directory, profile_name, junit_relpath))
    for candidate in junit_candidates:
        candidate.unlink(missing_ok=True)

    print(f"Cargo nextest {batch_name}: {len(listed.cases)} tests across {len(target_files)} targets", file=sys.stderr)
    error: str | None = None
    try:
        run_proc = subprocess.run(
            ["cargo", "nextest", "run", "--no-fail-fast", "--no-tests=fail", *common],
            cwd=request.cwd, env=env, stdout=sys.stderr, stderr=sys.stderr,
        )
        status = run_proc.returncode if run_proc.returncode >= 0 else 1
        if run_proc.returncode < 0:
            error = f"signal {-run_proc.returncode}"
    except OSError as exc:
        status, error = 1, str(exc)

    junit_src = next((candidate for candidate in junit_candidates if candidate.is_file()), None)
    junit_copy = request.output_directory / f"junit-{batch_name}.xml"
    executed, failed, durations = None, None, {}
    if junit_src is not None:
        shutil.copy2(junit_src, junit_copy)
        executed, failed, durations = _verify_batch_junit(
            junit_copy, listed_by_file, target_files, workspace, status
        )
    return status, error, executed, failed, durations


def _execute_nextest_batch(
    request: CargoRunRequest,
    workspace: CargoWorkspace,
    *,
    shard: int,
    target_files: list[str],
    affected: bool,
    full: bool,
    kind: str,
    env: dict[str, str],
    explicit_filterset: str | None = None,
    profile_override: str | None = None,
    config_override: Path | None = None,
    junit_relpath_override: str | None = None,
) -> tuple[BatchExecution, dict[str, float]]:
    """Run `cargo nextest list` then `cargo nextest run` for one batch via `--tool-config-file`."""
    batch_name = BatchExecution(
        shard=shard, affected=affected, exit_code=0, duration_ms=0, executed_files=None, kind=kind
    ).report_name
    profile_name = profile_override or f"ci-esta-{batch_name.replace('_', '-')}"
    junit_relpath = junit_relpath_override or f"junit-{batch_name}.xml"
    packages = sorted({workspace.file_to_target[f].package for f in target_files if f in workspace.file_to_target})
    config_path = config_override or _prepare_batch_config(
        request, workspace, batch_name=batch_name, profile_name=profile_name,
        junit_relpath=junit_relpath, target_files=target_files, full=full,
        kind=kind, explicit_filterset=explicit_filterset,
    )

    before = time.perf_counter()
    scope = _scope_args(request, packages, full=full)
    common = ["--tool-config-file", f"ci-esta:{config_path}", "--profile", profile_name, *scope, *request.nextest_args]
    listed, list_rc, list_err = _nextest_list(request, common, env)
    if listed is None:
        return (
            BatchExecution(
                shard=shard, affected=affected, exit_code=list_rc,
                duration_ms=(time.perf_counter() - before) * 1000,
                executed_files=None, error=list_err, kind=kind, failed_files=None,
            ),
            {},
        )
    # Invariant I4: a scoped run matching 0 tests (e.g. testless [[bin]]) must not crash with exit 4.
    if not listed.cases and not full:
        return (
            BatchExecution(
                shard=shard, affected=affected, exit_code=0,
                duration_ms=(time.perf_counter() - before) * 1000,
                executed_files=sorted(target_files), kind=kind, failed_files=[],
            ),
            {},
        )

    listed_by_file: dict[str, set[tuple[str, str]]] = {}
    for case in listed.cases:
        if (owner := workspace.binary_to_file.get(case.binary_id)) is not None:
            listed_by_file.setdefault(owner, set()).add((case.binary_id, case.test_name))

    status, error, executed, failed, durations = _finalize_batch_run(
        request, workspace, listed=listed, listed_by_file=listed_by_file,
        target_files=target_files, common=common, batch_name=batch_name,
        profile_name=profile_name, junit_relpath=junit_relpath, env=env,
    )
    return (
        BatchExecution(
            shard=shard, affected=affected, exit_code=status,
            duration_ms=(time.perf_counter() - before) * 1000,
            executed_files=executed, error=error, kind=kind, failed_files=failed,
        ),
        durations,
    )


def _run_doctests(
    request: CargoRunRequest,
    packages: list[str],
    *,
    full: bool,
    env: dict[str, str],
) -> tuple[int, float]:
    """Run `cargo test --doc` for affected doctest-enabled library packages (Invariant I5)."""
    cmd = ["cargo", "test", "--doc"]
    if request.manifest_path != "Cargo.toml":
        cmd.extend(["--manifest-path", str((request.cwd / request.manifest_path).resolve())])
    if full:
        cmd.append("--workspace")
    else:
        for pkg in sorted(set(packages)):
            cmd.extend(["-p", pkg])
    cmd.extend(request.cargo_args)
    before = time.perf_counter()
    proc = subprocess.run(cmd, cwd=request.cwd, env=env, stdout=sys.stderr, stderr=sys.stderr)
    status = proc.returncode if proc.returncode >= 0 else 1
    return status, (time.perf_counter() - before) * 1000


def _update_timing_history(
    history_path: Path,
    observed_durations: dict[str, float],
    tracked_targets: list[str],
) -> None:
    """Update `TimingHistory` with canonical `<target_file>::<test_name>` durations on green runs."""
    if not observed_durations:
        return
    now = datetime.now(timezone.utc)
    stamp = observation_stamp(now)
    history: TimingHistory | None = None
    if history_path.is_file():
        try:
            loaded = TimingHistory.model_validate_json(history_path.read_text(encoding="utf-8"))
            if loaded.dialect == "nextest":
                history = loaded
        except (OSError, ValueError):
            history = None
    if history is None:
        history = TimingHistory(key="cargo-nextest", dialect="nextest")
    merge_observations(history.observations, observed_durations, stamp)
    history.tracked_files = set(tracked_targets)
    history.inventory_at = now
    history.inventory_stamp = stamp
    history.expire(now)
    write_atomic_text(history.model_dump_json(indent=2) + "\n", history_path)


def cargo_work_selection_report(execution: CargoExecution, context: ReportContext) -> WorkSelectionV1:
    """Build `WorkSelectionV1` reusing `testing/native/report.py`, adding a Rust doctests decision (I5)."""
    base = work_selection_report(execution, context)
    if execution.doctest_exit_code is None and not execution.doctest_packages:
        return base
    doctest_status = (
        "passed" if execution.doctest_exit_code == 0
        else "failed" if execution.doctest_exit_code is not None
        else "not_run"
    )
    doctest_duration = execution.doctest_duration_ms
    doctest_decision = WorkDecisionV1(
        name="Rust doctests",
        decision="run" if execution.doctest_exit_code is not None or execution.fallback else "unaffected",
        reason=(
            f"cargo test --doc for {len(execution.doctest_packages)} package(s): "
            f"{', '.join(execution.doctest_packages)}"
            if execution.doctest_packages
            else "No doctest-enabled library packages affected"
        ),
        execution=(
            WorkExecutionV1(
                mode="full" if execution.mode == "full" else "scoped",
                status=doctest_status,
                total_files=len(execution.doctest_packages),
                executed_files=list(execution.doctest_packages),
                always_run_files=[],
                duration_seconds=(
                    doctest_duration / 1000
                    if doctest_duration is not None and math.isfinite(doctest_duration)
                    else None
                ),
                tested_sha=execution.tested_sha,
                base_sha=execution.base or None,
                cpu_count=execution.cpu_count,
                runtime=f"Cargo {execution.cargo_version}",
            )
            if execution.doctest_exit_code is not None
            else None
        ),
    )
    return base.model_copy(update={"decisions": [*base.decisions, doctest_decision]})


def _execute_sharded_remaining(
    request: CargoRunRequest,
    workspace: CargoWorkspace,
    remaining: list[str],
    *,
    full: bool,
    costs: dict[str, float],
    env: dict[str, str],
) -> tuple[list[BatchExecution], dict[str, float]]:
    """List remaining tests, balance into shards, and execute either `shard_index` or all shards."""
    packages = sorted({workspace.file_to_target[f].package for f in remaining if f in workspace.file_to_target})
    list_cfg = _prepare_batch_config(
        request,
        workspace,
        batch_name="shard-list",
        profile_name="ci-esta-list",
        junit_relpath="junit.xml",
        target_files=remaining,
        full=full,
        kind="batch",
        explicit_filterset=None,
    )
    scope = _scope_args(request, packages, full=full)
    common = ["--tool-config-file", f"ci-esta:{list_cfg}", "--profile", "ci-esta-list", *scope, *request.nextest_args]
    listed, list_rc, list_err = _nextest_list(request, common, env)
    if listed is None:
        return (
            [BatchExecution(shard=request.shard_index or 1, affected=not full, exit_code=list_rc,
                            duration_ms=0.0, executed_files=None, error=list_err, failed_files=None)],
            {},
        )

    specs = plan_nextest_shards(
        listed.cases, workspace.binary_to_file, request.shards, costs,
        output_dir=request.output_directory, inherits=request.profile, repo=request.cwd,
    )
    listed_files = {
        workspace.binary_to_file[case.binary_id]
        for case in listed.cases
        if case.binary_id in workspace.binary_to_file
    }
    empty_targets = sorted(set(remaining) - listed_files)
    selected_specs = [s for s in specs if request.shard_index is None or s.shard_index == request.shard_index]
    executions: list[BatchExecution] = []
    observed_durations: dict[str, float] = {}
    for spec in selected_specs:
        extra_empty = empty_targets if spec.shard_index == 1 else []
        if spec.case_count == 0:
            executions.append(
                BatchExecution(shard=spec.shard_index, affected=not full, exit_code=0,
                               duration_ms=0.0, executed_files=extra_empty, failed_files=[])
            )
            continue
        shard_targets = sorted(
            {
                workspace.binary_to_file[case.binary_id]
                for case in listed.cases
                if case.binary_id in workspace.binary_to_file and f"binary_id(={case.binary_id})" in spec.filterset
            }
            | set(extra_empty)
        )
        batch, durations = _execute_nextest_batch(
            request, workspace, shard=spec.shard_index, target_files=shard_targets or remaining,
            affected=not full, full=False, kind="batch", env=env,
            explicit_filterset=spec.filterset, profile_override=spec.profile_name,
            config_override=Path(spec.config_path), junit_relpath_override="junit.xml",
        )
        executions.append(batch)
        observed_durations.update(durations)
    return executions, observed_durations


def _run_batches(
    request: CargoRunRequest,
    workspace: CargoWorkspace,
    *,
    previous: list[str],
    remaining: list[str],
    full_plan: bool,
    costs: dict[str, float],
    env: dict[str, str],
) -> tuple[list[BatchExecution], dict[str, float], str]:
    executions: list[BatchExecution] = []
    observed_durations: dict[str, float] = {}
    outcome = "none"
    if previous:
        first, durations = _execute_nextest_batch(
            request, workspace, shard=1, target_files=previous,
            affected=False, full=False, kind="previous-failures", env=env,
        )
        executions.append(first)
        observed_durations.update(durations)
        outcome = "failed" if first.exit_code else "passed"
        if first.exit_code and request.stop_on_previous_failure:
            print(
                "Previously failing Cargo targets still fail; skipping remaining batches "
                f"(stop-on-previous-failure). Failed: {', '.join(first.failed_files or previous)}",
                file=sys.stderr,
            )
            return executions, observed_durations, "stopped"

    if remaining:
        if request.shards > 1:
            batches, durations = _execute_sharded_remaining(
                request, workspace, remaining, full=full_plan and not previous, costs=costs, env=env
            )
            executions.extend(batches)
            observed_durations.update(durations)
        else:
            batch, durations = _execute_nextest_batch(
                request, workspace, shard=1, target_files=remaining,
                affected=not full_plan, full=full_plan and not previous, kind="batch", env=env,
            )
            executions.append(batch)
            observed_durations.update(durations)
    return executions, observed_durations, outcome


def _publish_cargo_execution(
    request: CargoRunRequest,
    result: CargoExecution,
    *,
    history_path: Path | None,
    observed_durations: dict[str, float],
    inventory: list[str],
    known: bool,
) -> CargoExecution:
    if (request.shard_index is None and not result.complete or request.shard_index is not None and not known) and result.exit_code == 0:
        print("Cargo execution inventory is incomplete; successful processes alone cannot establish validation", file=sys.stderr)
        result.exit_code = 1
    if history_path is not None and result.exit_code == 0:
        _update_timing_history(history_path, observed_durations, inventory)
    write_json(request.output_directory / "cargo-execution.json", result)
    if os.environ.get("GITHUB_RUN_ID"):
        write_json(request.output_directory / "ci-work-selection.json", cargo_work_selection_report(result, report_context()))
    append_outputs(
        mode=result.mode,
        fallback=result.fallback,
        **{
            "selected-packages": json.dumps(result.selected_packages),
            "doctest-packages": json.dumps(result.doctest_packages),
            "exit-code": result.exit_code,
        },
    )
    return result


def run_cargo_tests(request: CargoRunRequest) -> CargoExecution:
    """Select, run, verify, and report Cargo / cargo-nextest tests."""
    repo = request.cwd.resolve()
    history_path = Path(request.timing_history).resolve() if request.timing_history else None
    if history_path is not None and history_path.is_relative_to(repo):
        raise ValueError("Timing history must be outside the checkout")

    workspace = load_workspace(repo, manifest_path=request.manifest_path)
    inventory = sorted(target.file for target in workspace.test_targets)
    always_run = sorted(set(request.always_run_targets) | set(request.always_run_files))
    if not set(always_run).issubset(inventory):
        unknown = sorted(set(always_run) - set(inventory))
        raise ValueError(f"Always-run Cargo targets not found in workspace inventory: {', '.join(unknown)}")

    env = {**os.environ, "NEXTEST_PAGER": ""}
    cargo_version = _tool_version(["cargo", "--version"], repo, env)
    nextest_version = _tool_version(["cargo", "nextest", "--version"], repo, env)
    request = request.model_copy(
        update={
            "cwd": repo, "always_run_files": always_run, "test_files": inventory,
            "output_directory": request.output_directory.resolve(),
        }
    )
    runner = CargoRunner(
        manifest_path=request.manifest_path, selector=request.selector, cargo_selective=request.cargo_selective
    )
    plan = select_affected(request, runner)
    for warning in runner.last_warnings:
        print(f"ci-esta cargo: {warning}", file=sys.stderr)
    precision: str = runner.last_precision if runner.last_precision is not None and plan.mode != "full" else "full"

    plan, previous = admit_failed_tests(plan, inventory, request.previous_failures)
    request.output_directory.mkdir(parents=True, exist_ok=True)
    write_json(request.output_directory / "test-selection.json", plan)

    selected_targets = (
        list(workspace.test_targets) if plan.mode == "full"
        else [workspace.file_to_target[f] for f in (plan.selected_files or []) if f in workspace.file_to_target]
    )
    selected_packages = sorted({t.package for t in selected_targets})
    remaining = [f for f in (inventory if plan.mode == "full" else (plan.selected_files or [])) if f not in previous]

    started = time.perf_counter()
    executions, observed_durations, outcome = _run_batches(
        request, workspace, previous=previous, remaining=remaining,
        full_plan=plan.mode == "full", costs=load_timing_costs(history_path), env=env,
    )
    doctest_packages = (
        sorted({t.package for t in (workspace.targets if plan.mode == "full" else selected_targets) if t.doctest})
        if request.run_doctests and outcome != "stopped"
        else []
    )
    doctest_exit, doctest_duration_ms = (
        _run_doctests(request, doctest_packages, full=plan.mode == "full", env=env)
        if doctest_packages
        else (None, None)
    )

    known = all(batch.executed_files is not None for batch in executions)
    executed = sorted({file for batch in executions for file in (batch.executed_files or [])}) if known else None
    exit_code = next((batch.exit_code for batch in reversed(executions) if batch.exit_code), 0) or (doctest_exit or 0)
    result = CargoExecution(
        **plan.model_dump(),
        cargo_version=cargo_version, nextest_version=nextest_version, selector_precision=precision,  # type: ignore[arg-type]
        selected_packages=selected_packages, doctest_packages=doctest_packages,
        doctest_exit_code=doctest_exit, doctest_duration_ms=doctest_duration_ms,
        cpu_count=os.cpu_count(), total_files=len(inventory), always_run_files=always_run,
        executed_files=executed, executions=executions, duration_ms=(time.perf_counter() - started) * 1000,
        exit_code=exit_code, previous_failures=previous, previous_failures_outcome=outcome,
    )
    return _publish_cargo_execution(
        request, result, history_path=history_path,
        observed_durations=observed_durations, inventory=inventory, known=known,
    )
