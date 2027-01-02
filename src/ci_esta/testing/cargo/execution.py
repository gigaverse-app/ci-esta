"""Execute Cargo / cargo-nextest runs with conservative selection, canary batches, sharding, and doctests."""

from __future__ import annotations

import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Sequence
from datetime import datetime, timezone
from pathlib import Path

from ci_esta.ci_observability.work_selection import WorkDecisionV1, WorkExecutionV1, WorkSelectionV1
from ci_esta.git import tracked_files
from ci_esta.github_outputs import append_outputs
from ci_esta.testing.cargo.graph import CargoGraph, CargoRunner, close_cargo_graph, load_graph
from ci_esta.testing.cargo.models import BatchExecution, CargoExecution, CargoRunRequest
from ci_esta.testing.cargo.nextest import (
    NextestListResult,
    ShardPlan,
    build_filterset,
    load_timing_costs,
    parse_nextest_junit,
    parse_test_list,
    plan_nextest_shards,
    resolve_junit_path,
    write_tool_config,
)
from ci_esta.testing.cargo.workspace import CargoWorkspace, load_workspace
from ci_esta.testing.dependencies import declared_edges
from ci_esta.testing.native.models import ReportContext, SelectionPlan
from ci_esta.testing.native.report import report_context, work_selection_report, write_json
from ci_esta.testing.native.selection import admit_failed_tests, resolve_timing_history, select_affected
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
    full: bool = False,
    compile_full: bool | None = None,
    for_list: bool = False,
    extract_dir: Path | None = None,
    workspace_root: Path | None = None,
) -> list[str]:
    """Build Cargo/nextest scope arguments honoring Invariant I3 (compile scope & archive hygiene)."""
    use_workspace = full if compile_full is None else compile_full
    if request.archive_file:
        remap_root = (workspace_root or request.cwd).resolve()
        args = [
            "--archive-file",
            str(Path(request.archive_file).resolve()),
            "--workspace-remap",
            str(remap_root),
        ]
        if not for_list:
            resolved_extract = extract_dir if extract_dir is not None else _archive_extract_dir(request)
            args.extend(["--extract-to", str(resolved_extract), "--extract-overwrite"])
        return args
    args = []
    if request.manifest_path != "Cargo.toml":
        args.extend(["--manifest-path", str((request.cwd / request.manifest_path).resolve())])
    if use_workspace or request.compile_scope == "workspace":
        args.append("--workspace")
    else:
        for pkg in sorted(set(packages)):
            args.extend(["-p", pkg])
    args.extend(request.cargo_args)
    return args


def _positively_listed_files(
    target_files: Sequence[str],
    listed_binaries: set[str],
    workspace: CargoWorkspace,
) -> set[str]:
    return {
        target_file
        for target_file in target_files
        if (target := workspace.file_to_target.get(target_file)) is not None
        and target.binary_id in listed_binaries
    }


def _verify_batch_junit(
    junit_copy: Path,
    expected_by_file: dict[str, set[tuple[str, str]]],
    positively_listed: set[str],
    target_files: list[str],
    workspace: CargoWorkspace,
    status: int,
) -> tuple[list[str] | None, list[str] | None, dict[str, float], str | None]:
    """Verify every planned test case appeared in JUnit (I4) and extract failures & durations."""
    parsed = parse_nextest_junit(junit_copy)
    if parsed is None:
        return None, None, {}, "Missing or invalid JUnit XML report"
    observed, terminal_failures, case_durations = parsed
    all_expected = set().union(*expected_by_file.values()) if expected_by_file else set()
    missing_cases = all_expected - observed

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

    if missing_cases:
        return (
            None,
            failed_files,
            canonical_durations,
            f"Missing {len(missing_cases)} planned test case(s) in JUnit",
        )
    executed_files = sorted(f for f in target_files if f in positively_listed)
    unlisted = sorted(set(target_files) - positively_listed)
    err = f"Targets absent from nextest listing: {', '.join(unlisted)}" if unlisted else None
    return executed_files, failed_files, canonical_durations, err


def _nextest_list(
    request: CargoRunRequest,
    common: list[str],
    env: dict[str, str],
) -> tuple[NextestListResult | None, int, str | None]:
    cmd = ["cargo", "nextest", "list", "--message-format", "json", *common]
    stderr_lines: list[str] = []
    with subprocess.Popen(
        cmd,
        cwd=request.cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        errors="replace",
    ) as proc:
        assert proc.stdout is not None and proc.stderr is not None

        def _stream_stderr() -> None:
            assert proc.stderr is not None
            for line in proc.stderr:
                sys.stderr.write(line)
                sys.stderr.flush()
                stderr_lines.append(line)

        reader = threading.Thread(target=_stream_stderr, daemon=True)
        reader.start()
        stdout = proc.stdout.read()
        proc.stdout.close()
        returncode = proc.wait()
        reader.join()
    if returncode != 0:
        err = ("".join(stderr_lines) or stdout).strip() or f"nextest list failed ({returncode})"
        return None, returncode if returncode > 0 else 1, err
    return parse_test_list(stdout), 0, None


def _prepare_batch_config(
    request: CargoRunRequest,
    workspace: CargoWorkspace,
    *,
    batch_name: str,
    profile_name: str,
    junit_relpath: str,
    target_files: list[str],
    filter_full: bool,
    kind: str,
    explicit_filterset: str | None,
) -> Path:
    if explicit_filterset is not None:
        filterset: str | None = explicit_filterset
    elif filter_full and kind != "previous-failures":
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
        repo=workspace.workspace_root_path,
    )


def _junit_candidates(
    request: CargoRunRequest,
    workspace: CargoWorkspace,
    *,
    listed_target_dir: Path | None,
    profile_name: str,
    junit_relpath: str,
) -> list[Path]:
    ws_root = workspace.workspace_root_path
    env_target_raw = (os.environ.get("CARGO_TARGET_DIR") or "").strip()
    env_target_dir: Path | None = None
    if env_target_raw:
        raw_path = Path(env_target_raw)
        env_target_dir = raw_path if raw_path.is_absolute() else (ws_root / raw_path)
    dirs: list[Path] = []
    # cargo-nextest's default `[store].dir` is `<workspace_root>/target/nextest` even when
    # `CARGO_TARGET_DIR` points outside the repository, so always check `ws_root / "target"`
    # alongside `listed_target_dir`, `workspace.target_directory`, and `CARGO_TARGET_DIR`.
    for candidate_dir in (
        ws_root / "target",
        listed_target_dir,
        workspace.target_directory,
        env_target_dir,
        (_archive_extract_dir(request) / "target") if request.archive_file else None,
    ):
        if candidate_dir is None:
            continue
        resolved = candidate_dir.resolve()
        if resolved not in dirs:
            dirs.append(resolved)
    return [resolve_junit_path(ws_root, target_dir, profile_name, junit_relpath) for target_dir in dirs]


def _finalize_batch_run(
    request: CargoRunRequest,
    workspace: CargoWorkspace,
    *,
    listed_target_dir: Path | None,
    expected_by_file: dict[str, set[tuple[str, str]]],
    positively_listed: set[str],
    target_files: list[str],
    case_count: int,
    run_common: list[str],
    batch_name: str,
    profile_name: str,
    junit_relpath: str,
    env: dict[str, str],
) -> tuple[int, str | None, list[str] | None, list[str] | None, dict[str, float]]:
    junit_candidates = _junit_candidates(
        request, workspace, listed_target_dir=listed_target_dir, profile_name=profile_name, junit_relpath=junit_relpath
    )
    for candidate in junit_candidates:
        candidate.unlink(missing_ok=True)

    print(f"Cargo nextest {batch_name}: {case_count} tests across {len(target_files)} targets", file=sys.stderr)
    error: str | None = None
    try:
        run_proc = subprocess.run(
            ["cargo", "nextest", "run", "--no-fail-fast", "--no-tests=fail", *run_common],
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
        executed, failed, durations, verify_err = _verify_batch_junit(
            junit_copy, expected_by_file, positively_listed, target_files, workspace, status
        )
        if verify_err is not None and error is None:
            error = verify_err
    return status, error, executed, failed, durations


def _empty_batch_result(
    *,
    shard: int,
    affected: bool,
    filter_full: bool,
    kind: str,
    target_files: list[str],
    positively_listed: set[str],
    elapsed_ms: float,
) -> BatchExecution:
    if filter_full:
        return BatchExecution(
            shard=shard, affected=affected, exit_code=1, duration_ms=elapsed_ms,
            executed_files=None, error="Full Cargo run listed zero matching tests",
            kind=kind, failed_files=None,
        )
    unlisted = sorted(set(target_files) - positively_listed)
    return BatchExecution(
        shard=shard, affected=affected, exit_code=1 if unlisted else 0, duration_ms=elapsed_ms,
        executed_files=sorted(positively_listed),
        error=f"Targets absent from nextest listing: {', '.join(unlisted)}" if unlisted else None,
        kind=kind, failed_files=None if unlisted else [],
    )


def _execute_nextest_batch(
    request: CargoRunRequest,
    workspace: CargoWorkspace,
    *,
    shard: int,
    target_files: list[str],
    affected: bool,
    compile_full: bool,
    filter_full: bool,
    kind: str,
    env: dict[str, str],
    explicit_filterset: str | None = None,
    profile_override: str | None = None,
    config_override: Path | None = None,
    junit_relpath_override: str | None = None,
    planned_cases: Sequence[tuple[str, str]] | None = None,
    planned_listed_binaries: set[str] | None = None,
    listed_target_dir: Path | None = None,
) -> tuple[BatchExecution, dict[str, float]]:
    """Run `cargo nextest list` (unless pre-planned) then `cargo nextest run` for one batch."""
    batch_name = BatchExecution(
        shard=shard, affected=affected, exit_code=0, duration_ms=0, executed_files=None, kind=kind
    ).report_name
    profile_name = profile_override or f"ci-esta-{batch_name.replace('_', '-')}"
    junit_relpath = junit_relpath_override or f"junit-{batch_name}.xml"
    packages = sorted({workspace.file_to_target[f].package for f in target_files if f in workspace.file_to_target})
    config_path = config_override or _prepare_batch_config(
        request, workspace, batch_name=batch_name, profile_name=profile_name,
        junit_relpath=junit_relpath, target_files=target_files, filter_full=filter_full,
        kind=kind, explicit_filterset=explicit_filterset,
    )

    before = time.perf_counter()
    ws_root = workspace.workspace_root_path
    base_flags = ["--config-file", str(config_path), "--profile", profile_name]

    if planned_cases is None:
        list_scope = _scope_args(request, packages, compile_full=compile_full, for_list=True, workspace_root=ws_root)
        listed, list_rc, list_err = _nextest_list(request, [*base_flags, *list_scope, *request.nextest_args], env)
        if listed is None:
            return (
                BatchExecution(
                    shard=shard, affected=affected, exit_code=list_rc,
                    duration_ms=(time.perf_counter() - before) * 1000,
                    executed_files=None, error=list_err, kind=kind, failed_files=None,
                ),
                {},
            )
        listed_target_dir = listed.target_directory
        listed_binaries = set(listed.binaries)
        cases = [(case.binary_id, case.test_name) for case in listed.cases]
    else:
        listed_binaries = set(planned_listed_binaries or ())
        cases = list(planned_cases)

    positively_listed = _positively_listed_files(target_files, listed_binaries, workspace)
    if not cases:
        return (
            _empty_batch_result(
                shard=shard, affected=affected, filter_full=filter_full, kind=kind,
                target_files=target_files, positively_listed=positively_listed,
                elapsed_ms=(time.perf_counter() - before) * 1000,
            ),
            {},
        )

    expected_by_file: dict[str, set[tuple[str, str]]] = {}
    for bid, test_name in cases:
        if (owner := workspace.binary_to_file.get(bid)) is not None:
            expected_by_file.setdefault(owner, set()).add((bid, test_name))

    run_scope = _scope_args(request, packages, compile_full=compile_full, for_list=False, workspace_root=ws_root)
    status, error, executed, failed, durations = _finalize_batch_run(
        request, workspace, listed_target_dir=listed_target_dir, expected_by_file=expected_by_file,
        positively_listed=positively_listed, target_files=target_files, case_count=len(cases),
        run_common=[*base_flags, *run_scope, *request.nextest_args], batch_name=batch_name,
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


def _doctest_scope_packages(
    workspace: CargoWorkspace,
    doctest_packages: Sequence[str],
    selected_packages: Sequence[str],
) -> list[str]:
    """Expand scoped doctest `-p` packages to include every compiled library-bearing package.

    Preserves Cargo's unified feature set from the preceding `cargo nextest` build so
    `cargo test --doc` reuses compiled `.rlib` artifacts instead of triggering a second build.
    """
    lib_packages = {target.package for target in workspace.targets if target.kind in {"lib", "proc-macro"}}
    return sorted(set(doctest_packages) | (set(selected_packages) & lib_packages))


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
    """Build `WorkSelectionV1` reusing `testing/native/report.py`, adding an independent Rust doctests decision."""
    base = work_selection_report(
        execution.model_copy(update={"exit_code": execution.nextest_exit_code}),
        context,
    )
    if not (execution.run_doctests or execution.doctest_exit_code is not None or execution.doctest_packages):
        return base
    stopped = execution.previous_failures_outcome == "stopped" and execution.doctest_exit_code is None
    if execution.doctest_exit_code is not None:
        doctest_decision_kind = "run"
        doctest_reason = (
            f"cargo test --doc for {len(execution.doctest_packages)} package(s): "
            f"{', '.join(execution.doctest_packages)}"
        )
        doctest_exec: WorkExecutionV1 | None = WorkExecutionV1(
            mode="full" if execution.mode == "full" else "scoped",
            status="passed" if execution.doctest_exit_code == 0 else "failed",
            total_files=len(execution.doctest_packages),
            executed_files=list(execution.doctest_packages),
            always_run_files=[],
            duration_seconds=(
                execution.doctest_duration_ms / 1000
                if execution.doctest_duration_ms is not None and math.isfinite(execution.doctest_duration_ms)
                else None
            ),
            tested_sha=execution.tested_sha,
            base_sha=execution.base or None,
            cpu_count=execution.cpu_count,
            runtime=f"Cargo {execution.cargo_version}",
        )
    elif stopped:
        doctest_decision_kind = "run"
        doctest_reason = "Skipped because previous-failures canary failed (stop-on-previous-failure)"
        doctest_exec = WorkExecutionV1(
            mode="full" if execution.mode == "full" else "scoped",
            status="not_run",
            total_files=len(execution.doctest_packages),
            executed_files=[],
            always_run_files=[],
            duration_seconds=None,
            tested_sha=execution.tested_sha,
            base_sha=execution.base or None,
            cpu_count=execution.cpu_count,
            runtime=f"Cargo {execution.cargo_version}",
        )
    else:
        doctest_decision_kind = "unaffected"
        doctest_reason = "No doctest-enabled library packages affected"
        doctest_exec = None

    doctest_decision = WorkDecisionV1(
        name="Rust doctests",
        decision=doctest_decision_kind,  # type: ignore[arg-type]
        reason=doctest_reason,
        execution=doctest_exec,
    )
    return base.model_copy(update={"decisions": [*base.decisions, doctest_decision]})


def _list_remaining_for_sharding(
    request: CargoRunRequest,
    workspace: CargoWorkspace,
    remaining: list[str],
    *,
    compile_full: bool,
    filter_full: bool,
    env: dict[str, str],
) -> tuple[NextestListResult | None, int, str | None]:
    packages = sorted({workspace.file_to_target[f].package for f in remaining if f in workspace.file_to_target})
    list_cfg = _prepare_batch_config(
        request, workspace, batch_name="shard-list", profile_name="ci-esta-list",
        junit_relpath="junit.xml", target_files=remaining, filter_full=filter_full,
        kind="batch", explicit_filterset=None,
    )
    list_scope = _scope_args(
        request, packages, compile_full=compile_full, for_list=True, workspace_root=workspace.workspace_root_path
    )
    common = ["--config-file", str(list_cfg), "--profile", "ci-esta-list", *list_scope, *request.nextest_args]
    return _nextest_list(request, common, env)


def _validate_saved_shard_plan(
    plan: ShardPlan,
    request: CargoRunRequest,
    workspace: CargoWorkspace,
    tested_sha: str,
    remaining: list[str],
    *,
    compile_full: bool,
    filter_full: bool,
    env: dict[str, str],
) -> tuple[NextestListResult | None, str | None]:
    """Validate saved `ShardPlan` metadata, revision, and live test-case/binary sets before running."""
    if request.shard_index is not None and request.shard_index > plan.total_shards:
        raise ValueError(f"shard_index ({request.shard_index}) exceeds shard_plan total_shards ({plan.total_shards})")
    mismatches: list[str] = []
    if plan.manifest_path != workspace.manifest_path:
        mismatches.append(f"manifest_path ({plan.manifest_path!r} != {workspace.manifest_path!r})")
    if plan.profile != request.profile:
        mismatches.append(f"profile ({plan.profile!r} != {request.profile!r})")
    if plan.archive_mode != bool(request.archive_file):
        mismatches.append(f"archive_mode ({plan.archive_mode} != {bool(request.archive_file)})")
    if not request.archive_file and plan.cargo_args != list(request.cargo_args):
        mismatches.append(f"cargo_args ({plan.cargo_args!r} != {list(request.cargo_args)!r})")
    if plan.nextest_args != list(request.nextest_args):
        mismatches.append(f"nextest_args ({plan.nextest_args!r} != {list(request.nextest_args)!r})")
    if not plan.tested_sha or (tested_sha and plan.tested_sha != tested_sha):
        mismatches.append(f"tested_sha ({plan.tested_sha!r} != {tested_sha!r})")
    if mismatches:
        return None, f"Shard plan does not match current run: {'; '.join(mismatches)}"
    if filter_full and not any(spec.cases for spec in plan.shards):
        return None, "Full Cargo shard plan contains zero tests"

    listed, _list_rc, list_err = _list_remaining_for_sharding(
        request, workspace, remaining, compile_full=compile_full, filter_full=filter_full, env=env
    )
    if listed is None:
        return None, list_err or "Failed to verify shard plan against cargo nextest list"
    live_cases = {(case.binary_id, case.test_name) for case in listed.cases}
    planned_cases = {case for spec in plan.shards for case in spec.cases}
    if missing_cases := live_cases - planned_cases:
        return listed, f"Shard plan is stale: missing {len(missing_cases)} live test case(s)"
    if filter_full and (extra_cases := planned_cases - live_cases):
        return listed, f"Shard plan is stale: contains {len(extra_cases)} absent test case(s)"

    live_binaries = set(listed.binaries)
    planned_binaries = set(plan.listed_binaries)
    if filter_full and live_binaries != planned_binaries:
        absent = sorted(planned_binaries - live_binaries)
        extra = sorted(live_binaries - planned_binaries)
        return listed, f"Shard plan binary mismatch: absent_from_live={absent}, extra_in_live={extra}"
    required_binaries = {workspace.file_to_target[f].binary_id for f in remaining if f in workspace.file_to_target}
    if missing_live := sorted(required_binaries - live_binaries):
        return listed, f"Targets absent from live nextest listing: {missing_live}"
    if missing_planned := sorted(live_binaries - planned_binaries):
        return listed, f"Shard plan is stale: missing listed binaries {missing_planned}"
    return listed, None


def _load_or_build_shard_plan(
    request: CargoRunRequest,
    workspace: CargoWorkspace,
    remaining: list[str],
    *,
    tested_sha: str,
    compile_full: bool,
    filter_full: bool,
    costs: dict[str, float],
    env: dict[str, str],
) -> tuple[ShardPlan | None, Path, Path | None, set[str], list[str], BatchExecution | None]:
    if request.shard_plan is not None:
        plan_path = request.shard_plan.resolve()
        plan = ShardPlan.model_validate_json(plan_path.read_text(encoding="utf-8"))
        listed, err = _validate_saved_shard_plan(
            plan, request, workspace, tested_sha, remaining,
            compile_full=compile_full, filter_full=filter_full, env=env,
        )
        if err is not None or listed is None:
            return (
                None,
                plan_path.parent,
                listed.target_directory if listed is not None else None,
                set(),
                [],
                BatchExecution(
                    shard=request.shard_index or 1, affected=not compile_full, exit_code=1,
                    duration_ms=0.0, executed_files=None, error=err, failed_files=None,
                ),
            )
        live_binaries = set(listed.binaries)
        positively_listed = _positively_listed_files(remaining, live_binaries, workspace)
        live_case_files = {
            workspace.binary_to_file[case.binary_id]
            for case in listed.cases
            if case.binary_id in workspace.binary_to_file
        }
        return plan, plan_path.parent, listed.target_directory, live_binaries, sorted(positively_listed - live_case_files), None

    listed, list_rc, list_err = _list_remaining_for_sharding(
        request, workspace, remaining, compile_full=compile_full, filter_full=filter_full, env=env
    )
    if listed is None:
        return (
            None,
            request.output_directory,
            None,
            set(),
            [],
            BatchExecution(
                shard=request.shard_index or 1, affected=not compile_full, exit_code=list_rc,
                duration_ms=0.0, executed_files=None, error=list_err, failed_files=None,
            ),
        )
    if filter_full and not listed.cases:
        return (
            None,
            request.output_directory,
            listed.target_directory,
            set(),
            [],
            BatchExecution(
                shard=request.shard_index or 1, affected=not compile_full, exit_code=1,
                duration_ms=0.0, executed_files=None,
                error="Full Cargo run listed zero matching tests", failed_files=None,
            ),
        )
    listed_binaries = set(listed.binaries)
    positively_listed = _positively_listed_files(remaining, listed_binaries, workspace)
    listed_case_files = {
        workspace.binary_to_file[case.binary_id]
        for case in listed.cases
        if case.binary_id in workspace.binary_to_file
    }
    empty_targets = sorted(positively_listed - listed_case_files)
    specs = plan_nextest_shards(
        listed.cases, workspace.binary_to_file, request.shards, costs,
        output_dir=request.output_directory, inherits=request.profile, repo=workspace.workspace_root_path,
    )
    plan = ShardPlan(
        tested_sha=tested_sha,
        manifest_path=workspace.manifest_path,
        profile=request.profile,
        cargo_args=[] if request.archive_file else list(request.cargo_args),
        nextest_args=list(request.nextest_args),
        archive_mode=bool(request.archive_file),
        total_shards=len(specs),
        listed_binaries=sorted(listed_binaries),
        empty_targets=empty_targets,
        shards=specs,
    )
    return plan, request.output_directory, listed.target_directory, listed_binaries, empty_targets, None


def _execute_sharded_remaining(
    request: CargoRunRequest,
    workspace: CargoWorkspace,
    remaining: list[str],
    *,
    tested_sha: str,
    compile_full: bool,
    filter_full: bool,
    costs: dict[str, float],
    env: dict[str, str],
) -> tuple[list[BatchExecution], dict[str, float]]:
    """Execute pre-planned or dynamically balanced shards with positive live listing & case verification."""
    plan, config_base, listed_target_dir, listed_binaries, empty_targets, err_batch = _load_or_build_shard_plan(
        request, workspace, remaining, tested_sha=tested_sha,
        compile_full=compile_full, filter_full=filter_full, costs=costs, env=env,
    )
    if plan is None:
        assert err_batch is not None
        return [err_batch], {}

    unlisted_remaining = sorted(set(remaining) - _positively_listed_files(remaining, listed_binaries, workspace))
    selected_specs = [s for s in plan.shards if request.shard_index is None or s.shard_index == request.shard_index]
    executions: list[BatchExecution] = []
    observed_durations: dict[str, float] = {}
    for spec in selected_specs:
        extra_empty = list(empty_targets) if spec.shard_index == 1 else []
        shard_targets = sorted(set(spec.target_files) | set(extra_empty))
        if spec.case_count == 0:
            executions.append(
                BatchExecution(
                    shard=spec.shard_index, affected=not compile_full,
                    exit_code=1 if (request.shard_index is not None and unlisted_remaining) else 0,
                    duration_ms=0.0,
                    executed_files=None if (request.shard_index is not None and unlisted_remaining) else extra_empty,
                    error=(
                        f"Targets absent from nextest listing: {', '.join(unlisted_remaining)}"
                        if (request.shard_index is not None and unlisted_remaining)
                        else None
                    ),
                    failed_files=None if (request.shard_index is not None and unlisted_remaining) else [],
                )
            )
            continue
        batch, durations = _execute_nextest_batch(
            request, workspace, shard=spec.shard_index, target_files=shard_targets,
            affected=not compile_full, compile_full=compile_full, filter_full=False, kind="batch", env=env,
            explicit_filterset=spec.filterset, profile_override=spec.profile_name,
            config_override=(config_base / spec.config_path).resolve(), junit_relpath_override="junit.xml",
            planned_cases=spec.cases, planned_listed_binaries=listed_binaries, listed_target_dir=listed_target_dir,
        )
        if request.shard_index is not None and unlisted_remaining and batch.exit_code == 0:
            batch = batch.model_copy(
                update={
                    "exit_code": 1,
                    "executed_files": None,
                    "error": f"Targets absent from nextest listing: {', '.join(unlisted_remaining)}",
                }
            )
        executions.append(batch)
        observed_durations.update(durations)
    return executions, observed_durations


def _run_batches(
    request: CargoRunRequest,
    workspace: CargoWorkspace,
    *,
    tested_sha: str,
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
            affected=False, compile_full=full_plan, filter_full=False, kind="previous-failures", env=env,
        )
        executions.append(first)
        observed_durations.update(durations)
        covered = first.executed_files is not None and set(previous).issubset(first.executed_files)
        outcome = "failed" if (first.exit_code or not covered) else "passed"
        if first.exit_code and request.stop_on_previous_failure:
            print(
                "Previously failing Cargo targets still fail; skipping remaining batches "
                f"(stop-on-previous-failure). Failed: {', '.join(first.failed_files or previous)}",
                file=sys.stderr,
            )
            return executions, observed_durations, "stopped"

    if remaining:
        full_remaining = full_plan and (not previous or request.shard_index is not None)
        if request.shards > 1 or request.shard_plan is not None:
            batches, durations = _execute_sharded_remaining(
                request, workspace, remaining, tested_sha=tested_sha,
                compile_full=full_plan, filter_full=full_remaining, costs=costs, env=env,
            )
            executions.extend(batches)
            observed_durations.update(durations)
        else:
            batch, durations = _execute_nextest_batch(
                request, workspace, shard=1, target_files=remaining,
                affected=not full_plan, compile_full=full_plan, filter_full=full_remaining,
                kind="batch", env=env,
            )
            executions.append(batch)
            observed_durations.update(durations)
    return executions, observed_durations, outcome


def _select_doctest_packages(
    request: CargoRunRequest,
    workspace: CargoWorkspace,
    plan: SelectionPlan,
    cargo_graph: CargoGraph | None,
    files: set[str],
    declarations: dict[str, set[str]],
) -> list[str]:
    """Select affected doctest-enabled packages independently of `workspace.test_targets` (I5)."""
    if not request.run_doctests or not workspace.doctest_targets:
        return []
    if plan.mode == "full" or cargo_graph is None:
        return sorted({t.package for t in workspace.doctest_targets})
    changed = set(plan.changed_files)
    if not changed:
        return []
    doctest_files = [t.file for t in workspace.doctest_targets]
    try:
        closed = close_cargo_graph(cargo_graph, doctest_files, files, declarations)
    except ValueError:
        return sorted({t.package for t in workspace.doctest_targets})
    if any(deps & changed for deps in closed.setup.values()):
        return sorted({t.package for t in workspace.doctest_targets})
    affected = {
        target.package
        for target in workspace.doctest_targets
        if closed.inputs.get(target.file, set()) & changed
    }
    return sorted(affected)


def _doctest_only_modeled_paths(
    request: CargoRunRequest,
    workspace: CargoWorkspace,
    cargo_graph: CargoGraph | None,
    files: set[str],
    declarations: dict[str, set[str]],
) -> frozenset[str]:
    """Paths modeled by doctest-only targets when `run_doctests=True` (so they do not force full nextest)."""
    if not request.run_doctests or cargo_graph is None:
        return frozenset()
    doctest_only = [t.file for t in workspace.doctest_targets if not t.test]
    if not doctest_only:
        return frozenset()
    try:
        closed = close_cargo_graph(cargo_graph, doctest_only, files, declarations)
    except ValueError:
        return frozenset()
    return frozenset(set().union(*closed.inputs.values())) if closed.inputs else frozenset()


def _publish_cargo_execution(
    request: CargoRunRequest,
    result: CargoExecution,
    *,
    history_path: Path | None,
    observed_durations: dict[str, float],
    inventory: list[str],
    known: bool,
) -> CargoExecution:
    incomplete_single = request.shard_index is None and not result.complete
    incomplete_shard = request.shard_index is not None and not known
    if (incomplete_single or incomplete_shard) and result.nextest_exit_code == 0:
        expected_files = (
            inventory
            if result.mode == "full"
            else sorted(set(result.selected_files or []) | set(result.always_run_files) | set(result.previous_failures))
        )
        missing = sorted(set(expected_files) - set(result.executed_files or [])) if result.executed_files is not None else []
        detail = f" (missing targets: {', '.join(missing)})" if missing else ""
        print(
            f"Cargo execution inventory is incomplete{detail}; successful processes alone cannot establish validation",
            file=sys.stderr,
        )
        result.nextest_exit_code = 1
        result.exit_code = result.exit_code or 1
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


def _resolve_shard_costs(request: CargoRunRequest, history_path: Path | None) -> dict[str, float]:
    """Return shard timing hints, ignoring local histories on uncoordinated indexed shards."""
    if request.shard_index is not None and request.shard_plan is None:
        if history_path is not None:
            print(
                "ci-esta cargo: ignoring local timing-history for indexed shard without shard-plan; "
                "pass shard-plan from plan-cargo-shards for duration-balanced matrix shards",
                file=sys.stderr,
            )
        return {}
    return load_timing_costs(history_path)


def run_cargo_tests(request: CargoRunRequest) -> CargoExecution:
    """Select, run, verify, and report Cargo / cargo-nextest tests."""
    repo = request.cwd.resolve()
    history_path = resolve_timing_history(request.timing_history, repo)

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

    files: set[str] = set()
    declarations: dict[str, set[str]] = {}
    cargo_graph: CargoGraph | None = None
    if not request.full:
        try:
            files = set(tracked_files(repo))
            declarations = declared_edges(repo, files)
            cargo_graph, warnings = load_graph(
                repo, workspace, files, selector=request.selector, cargo_selective=request.cargo_selective
            )
            for warning in warnings:
                print(f"ci-esta cargo: {warning}", file=sys.stderr)
        except (OSError, ValueError, subprocess.SubprocessError):
            cargo_graph = None

    extra_ignored = _doctest_only_modeled_paths(request, workspace, cargo_graph, files, declarations)
    runner = CargoRunner(
        manifest_path=request.manifest_path, selector=request.selector, cargo_selective=request.cargo_selective,
        workspace=workspace, cargo_graph=cargo_graph, extra_ignored_paths=extra_ignored,
    )
    plan = select_affected(request, runner)
    precision: str = cargo_graph.precision if cargo_graph is not None and plan.mode != "full" else "full"

    # Capture original selection BEFORE canary admission so indexed matrix shards partition identically!
    base_selected = list(inventory if plan.mode == "full" else (plan.selected_files or []))
    admitted_previous = request.previous_failures if request.shard_index in (None, 1) else []
    plan, previous = admit_failed_tests(plan, inventory, admitted_previous)
    request.output_directory.mkdir(parents=True, exist_ok=True)
    write_json(request.output_directory / "test-selection.json", plan)

    selected_targets = (
        list(workspace.test_targets) if plan.mode == "full"
        else [workspace.file_to_target[f] for f in (plan.selected_files or []) if f in workspace.file_to_target]
    )
    selected_packages = sorted({t.package for t in selected_targets})
    remaining = (
        list(base_selected)
        if request.shard_index is not None
        else [f for f in base_selected if f not in previous]
    )
    shard_costs = _resolve_shard_costs(request, history_path)

    started = time.perf_counter()
    executions, observed_durations, outcome = _run_batches(
        request, workspace, tested_sha=plan.tested_sha, previous=previous, remaining=remaining,
        full_plan=plan.mode == "full", costs=shard_costs, env=env,
    )
    nextest_duration_ms = (time.perf_counter() - started) * 1000
    doctest_packages = _select_doctest_packages(request, workspace, plan, cargo_graph, files, declarations)
    doctest_cmd_packages = _doctest_scope_packages(workspace, doctest_packages, selected_packages)
    doctest_exit, doctest_duration_ms = (
        _run_doctests(request, doctest_cmd_packages, full=plan.mode == "full", env=env)
        if doctest_packages and outcome != "stopped"
        else (None, None)
    )

    known = all(batch.executed_files is not None for batch in executions)
    executed = sorted({file for batch in executions for file in (batch.executed_files or [])}) if known else None
    nextest_exit = next((batch.exit_code for batch in reversed(executions) if batch.exit_code), 0)
    exit_code = nextest_exit or (doctest_exit or 0)
    result = CargoExecution(
        **plan.model_dump(),
        cargo_version=cargo_version, nextest_version=nextest_version, selector_precision=precision,  # type: ignore[arg-type]
        selected_packages=selected_packages, run_doctests=request.run_doctests,
        nextest_exit_code=nextest_exit, doctest_packages=doctest_packages,
        doctest_exit_code=doctest_exit, doctest_duration_ms=doctest_duration_ms,
        cpu_count=os.cpu_count(), total_files=len(inventory), always_run_files=always_run,
        executed_files=executed, executions=executions, duration_ms=nextest_duration_ms,
        exit_code=exit_code, previous_failures=previous, previous_failures_outcome=outcome,
    )
    return _publish_cargo_execution(
        request, result, history_path=history_path,
        observed_durations=observed_durations, inventory=inventory, known=known,
    )
