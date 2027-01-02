"""CLI entrypoint for Cargo / cargo-nextest selection, execution, and duration-balanced sharding."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from pytest_selective.checkpoint import full_checkpoint_reason

from ci_esta.git import git
from ci_esta.github_outputs import append_outputs
from ci_esta.testing.cargo.execution import run_cargo_tests
from ci_esta.testing.cargo.models import CargoRunRequest
from ci_esta.testing.cargo.nextest import ShardPlan, load_timing_costs, parse_test_list, plan_nextest_shards
from ci_esta.testing.cargo.workspace import load_workspace
from ci_esta.testing.native.selection import read_previous_failures


def _request_from_env() -> CargoRunRequest:
    reason = full_checkpoint_reason(os.environ.get("CARGO_TEST_FULL") or "auto")
    shard_index_raw = (os.environ.get("CARGO_TEST_SHARD_INDEX") or "").strip()
    shard_plan_raw = (os.environ.get("CARGO_TEST_SHARD_PLAN") or "").strip()
    extract_to_raw = (os.environ.get("CARGO_TEST_EXTRACT_TO") or "").strip()
    return CargoRunRequest(
        cwd=Path(os.environ.get("CARGO_TEST_CWD") or "."),
        manifest_path=os.environ.get("CARGO_TEST_MANIFEST_PATH") or "Cargo.toml",
        base=os.environ.get("CARGO_TEST_BASE", ""),
        validated_head=os.environ.get("CARGO_TEST_VALIDATED_HEAD", ""),
        full=reason is not None,
        checkpoint_reason=reason,
        output_directory=Path(os.environ.get("CARGO_TEST_OUTPUT") or "cargo-test-selection"),
        profile=os.environ.get("CARGO_TEST_PROFILE") or "default",
        selector=os.environ.get("CARGO_TEST_SELECTOR") or "auto",  # type: ignore[arg-type]
        compile_scope=os.environ.get("CARGO_TEST_COMPILE_SCOPE") or "affected",  # type: ignore[arg-type]
        cargo_selective=os.environ.get("CARGO_SELECTIVE") or "cargo-selective",
        nextest_args=json.loads(os.environ.get("CARGO_NEXTEST_ARGS") or "[]"),
        cargo_args=json.loads(os.environ.get("CARGO_ARGS") or "[]"),
        shards=int(os.environ.get("CARGO_TEST_SHARDS") or "1"),
        shard_index=int(shard_index_raw) if shard_index_raw else None,
        shard_plan=Path(shard_plan_raw) if shard_plan_raw else None,
        archive_file=os.environ.get("CARGO_TEST_ARCHIVE_FILE") or None,
        extract_to=Path(extract_to_raw) if extract_to_raw else None,
        timing_history=os.environ.get("CARGO_TEST_TIMING_HISTORY") or None,
        previous_failures=read_previous_failures(os.environ.get("CARGO_TEST_PREVIOUS_FAILURES") or ""),
        stop_on_previous_failure=(os.environ.get("CARGO_TEST_STOP_ON_PREVIOUS_FAILURE") or "true") == "true",
        run_doctests=(os.environ.get("CARGO_TEST_DOCTESTS") or "false").lower() == "true",
        always_run_targets=json.loads(os.environ.get("CARGO_TEST_ALWAYS_RUN") or "[]"),
    )


def _cmd_plan_shards(args: argparse.Namespace) -> int:
    repo = args.repo.resolve()
    workspace = load_workspace(repo, manifest_path=args.manifest_path)
    ws_root = workspace.workspace_root_path
    cargo_args: list[str] = json.loads(args.cargo_args) if args.cargo_args else []
    nextest_args: list[str] = json.loads(args.nextest_args) if args.nextest_args else []
    try:
        tested_sha = git(repo, "rev-parse", "HEAD").strip()
    except (OSError, subprocess.SubprocessError):
        tested_sha = ""
    if args.list_json is not None:
        payload = args.list_json.read_text(encoding="utf-8")
    else:
        cmd = ["cargo", "nextest", "list", "--message-format", "json"]
        if args.archive_file:
            cmd.extend(["--archive-file", str(Path(args.archive_file).resolve()), "--workspace-remap", str(ws_root)])
        else:
            if args.manifest_path != "Cargo.toml":
                cmd.extend(["--manifest-path", str((repo / args.manifest_path).resolve())])
            cmd.append("--workspace")
            cmd.extend(cargo_args)
        if args.profile != "default":
            cmd.extend(["--profile", args.profile])
        cmd.extend(nextest_args)
        env = {**os.environ, "NEXTEST_PAGER": ""}
        payload = subprocess.run(cmd, cwd=repo, env=env, check=True, capture_output=True, text=True).stdout
    listed = parse_test_list(payload)
    costs = load_timing_costs(args.timing_history)
    output_dir = args.output_dir.resolve()
    specs = plan_nextest_shards(
        listed.cases,
        workspace.binary_to_file,
        args.shards,
        costs,
        output_dir=output_dir,
        inherits=args.profile,
        repo=ws_root,
    )
    listed_binaries = set(listed.binaries)
    listed_case_files = {
        workspace.binary_to_file[case.binary_id]
        for case in listed.cases
        if case.binary_id in workspace.binary_to_file
    }
    empty_targets = sorted(
        t.file
        for t in workspace.test_targets
        if t.binary_id in listed_binaries and t.file not in listed_case_files
    )
    plan = ShardPlan(
        tested_sha=tested_sha,
        manifest_path=workspace.manifest_path,
        profile=args.profile,
        cargo_args=[] if args.archive_file else cargo_args,
        nextest_args=nextest_args,
        archive_mode=bool(args.archive_file),
        total_shards=len(specs),
        listed_binaries=sorted(listed_binaries),
        empty_targets=empty_targets,
        shards=specs,
    )
    plan_file = output_dir / "shard-plan.json"
    plan_file.write_text(plan.model_dump_json(by_alias=True, indent=2) + "\n", encoding="utf-8")
    matrix = [{"shard": spec.shard_index, "profile": spec.profile_name, "config": spec.config_path} for spec in specs]
    append_outputs(shards=json.dumps(matrix), **{"plan-file": str(plan_file)})
    print(plan.model_dump_json(by_alias=True, indent=2))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ci_esta.testing.cargo.cli", description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser("run", help="Run Cargo / cargo-nextest tests with selection and evidence")
    run_parser.add_argument("--json-input", action="store_true", help="Read CargoRunRequest JSON from stdin")

    shards_parser = subparsers.add_parser("plan-shards", help="Write duration-balanced nextest shard tool configs")
    shards_parser.add_argument("--repo", type=Path, default=Path("."))
    shards_parser.add_argument("--manifest-path", default="Cargo.toml")
    shards_parser.add_argument("--shards", type=int, required=True)
    shards_parser.add_argument("--output-dir", type=Path, required=True)
    shards_parser.add_argument("--profile", default="default")
    shards_parser.add_argument("--list-json", type=Path, default=None)
    shards_parser.add_argument("--archive-file", default=None)
    shards_parser.add_argument("--cargo-args", default="[]")
    shards_parser.add_argument("--nextest-args", default="[]")
    shards_parser.add_argument("--timing-history", type=Path, default=None)

    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            request = CargoRunRequest.model_validate_json(sys.stdin.read()) if args.json_input else _request_from_env()
            result = run_cargo_tests(request)
            if args.json_input:
                print(result.model_dump_json(by_alias=True))
                return 0
            return result.exit_code
        if args.command == "plan-shards":
            return _cmd_plan_shards(args)
        parser.error(f"Unsupported command: {args.command}")
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
