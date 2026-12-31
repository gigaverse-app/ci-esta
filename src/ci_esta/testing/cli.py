"""
Command line interface for shared pytest timing utilities.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from ci_esta.extras import requires_selection
from ci_esta.testing.canary_run import (
    DEFAULT_COLLECT_TIMEOUT_SECONDS,
    DEFAULT_STAGE_BUDGET_SECONDS,
    prune_canary,
    run_canary,
)
from ci_esta.testing.coverage import read_coverage_summary
from ci_esta.testing.junit import (
    DEFAULT_CANARY_MAX_FILES,
    format_duration,
    format_failure_canary_summary,
    learn_junit_timings,
    plan_failure_canary,
    summarize_junit_timings,
    write_failure_canary_file,
    write_learned_timings,
)
from ci_esta.testing.local_shards import CPU_PLAN_NAME, LocalShardRunConfig, run_local_shards
from ci_esta.testing.runner_pools import plan_runner_pools
from ci_esta.testing.timing_store import TimingHistory, combine_histories, learn_with_history


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    pools = commands.add_parser("pools", help="Assign global shard ranges to bounded runner pools")
    pools.add_argument("--shards", type=int, required=True)
    pools.add_argument("--shards-per-runner", type=int, required=True)
    pools.add_argument("--github-output", type=Path)

    plan = commands.add_parser("plan", help="Write duration-balanced pytest path shards")
    plan.add_argument("--durations", type=Path, default=Path(".test_durations"))
    plan.add_argument("--test-root", action="append", type=Path, default=[])
    plan.add_argument("--shards", type=int, required=True)
    plan.add_argument("--output-dir", type=Path, required=True)
    plan.add_argument("--cpu-plan", type=Path, help="Override the CPU plan path (default: OUTPUT_DIR/ci-esta-cpu.json)")
    plan.add_argument("--parallel-path", action="append", type=Path, default=[],
                      help="Limit CPU weights to this exact test file (repeatable, default all planned work)")
    plan.add_argument("--threshold", type=float, default=50.0)
    plan.add_argument("--max-unit-tests", type=int, default=250)
    plan.add_argument("--max-unit-files", type=int, default=10)
    plan.add_argument("--unknown-test-file-duration", type=float, default=1.0)
    plan.add_argument("--exact-files", action="store_true")
    plan.add_argument("--split-config", type=Path,
                      help="Divide the slow files named by split_files in this pytest-selective or lane config")
    plan.add_argument("--test-file-pattern", action="append", default=[])

    local = commands.add_parser("run-local", help="Run independent shard commands concurrently on one runner")
    local.add_argument("--shards", type=int, required=True)
    local.add_argument("--first-shard", type=int, default=1)
    local.add_argument("--last-shard", type=int)
    local.add_argument("--log-dir", type=Path, required=True)
    local.add_argument("--cpu-plan", type=Path, help="Override the CPU plan path (default: PLAN_DIR/ci-esta-cpu.json)")
    local.add_argument("--plan-dir", type=Path, default=Path("splits"), help="The planner's output directory")
    local.add_argument("--no-adaptive-cpus", action="store_true", help="Assign just one CPU per local shard")
    local.add_argument("--cpu-budget", type=int, help="Local CPU limit for assigning a second CPU to long shards")
    local.add_argument("--success-tail-lines", type=int, default=20)
    local.add_argument("--failure-tail-lines", type=int, default=200)
    local.add_argument("--progress-interval-seconds", type=float, default=60)
    local.add_argument("shard_command", nargs=argparse.REMAINDER)

    merge = commands.add_parser("merge", help="Merge per-shard pytest duration manifests")
    merge.add_argument("input_files", nargs="+", type=Path)
    merge.add_argument("--output", "-o", type=Path, default=Path(".test_durations"))

    junit = commands.add_parser("junit", help="Summarize total and parallel JUnit time")
    junit.add_argument("junit_files", nargs="+", type=Path)

    slow = commands.add_parser("slow", help="List the slowest tests and repeated setup from recorded test times")
    slow.add_argument("junit_files", nargs="+", type=Path)
    slow.add_argument("--pytest-output", action="append", type=Path, default=[],
                      help="Output of pytest --durations=0, one run per file (repeatable)")
    slow.add_argument("--working-directory", type=Path, default=Path("."),
                      help='pytest\'s root directory, the "rootdir" that its output names')
    slow.add_argument("--limit", type=int, default=20, help="Most rows in each list")
    slow.add_argument("--json", action="store_true")

    learn = commands.add_parser("learn", help="Learn per-file scheduling costs from successful JUnit reports")
    learn.add_argument("junit_files", nargs="+", type=Path)
    learn.add_argument("--output", "-o", type=Path, default=Path(".test_durations"))
    learn.add_argument("--working-directory", type=Path, default=Path("."))
    learn.add_argument("--history", type=Path, help="Opt in to retained history at this JSON path")
    learn.add_argument("--history-key", default="default", help="Execution environment identity")
    learn.add_argument("--complete-files", action="store_true", help="Declare complete observed files within this lane")
    learn.add_argument("--observed-at", type=datetime.fromisoformat, help="Source run time with timezone; defaults to now")
    learn.add_argument("--tracked-files", type=Path, help="Complete checkout inventory, one path per line; defaults to Git")

    history = commands.add_parser("history", help="Merge immutable history snapshots and export scheduling costs")
    history.add_argument("snapshots", nargs="*", type=Path)
    history.add_argument("--history-key", default="default")
    history.add_argument("--output", "-o", type=Path, default=Path(".test_durations"))

    canary = commands.add_parser("canary", help="Select whole files with terminal failures from prior JUnit reports")
    canary.add_argument("junit_files", nargs="+", type=Path)
    canary.add_argument("--output", "-o", type=Path, required=True)
    canary.add_argument("--max-files", type=int, default=DEFAULT_CANARY_MAX_FILES)
    canary.add_argument("--working-directory", type=Path, default=Path("."))

    canary_run = commands.add_parser(
        "canary-run",
        help="Run planned canary files, dropping files the full matrix would not run; pytest args go after `--`",
    )
    canary_run.add_argument("canary_file", type=Path)
    canary_run.add_argument("--collect-timeout", type=float, default=DEFAULT_COLLECT_TIMEOUT_SECONDS)
    canary_run.add_argument("--stage-budget", type=float, default=DEFAULT_STAGE_BUDGET_SECONDS)
    canary_run.add_argument("--prune-only", action="store_true")
    canary_run.add_argument("--output", type=Path, default=None)

    coverage = commands.add_parser("coverage", help="Validate an existing coverage.py XML report")
    coverage.add_argument("coverage_xml", type=Path)
    coverage.add_argument("--fail-under", type=float, required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    """
    Run a timing utility subcommand.
    """
    raw_args = list(sys.argv[1:] if argv is None else argv)
    pytest_args: list[str] = []
    # argparse.REMAINDER cannot mix with subcommand options, so the pytest
    # argument tail after the first `--` is split off before parsing.
    if raw_args[:1] == ["canary-run"] and "--" in raw_args:
        separator = raw_args.index("--")
        raw_args, pytest_args = raw_args[:separator], raw_args[separator + 1 :]
    parser = _parser()
    args = parser.parse_args(raw_args)
    # pytest-selective is optional: only plan and merge need it, and they name the extra when it is missing.
    with requires_selection(f"ci-esta-pytest {args.command}"):
        return _run(parser, args, pytest_args)


def _run(parser: argparse.ArgumentParser, args: argparse.Namespace, pytest_args: list[str]) -> int:
    if args.command == "history":
        try:
            state = combine_histories(
                [TimingHistory.model_validate_json(path.read_bytes()) for path in args.snapshots],
                args.history_key, datetime.now(timezone.utc),
            )
            state.export(args.output)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        return 0
    if args.command == "learn":
        try:
            if args.history:
                learned = learn_with_history(
                    args.junit_files, history=args.history, key=args.history_key, output=args.output,
                    complete_files=args.complete_files,
                    observed_at=args.observed_at or datetime.now(timezone.utc),
                    working_directory=args.working_directory, inventory=args.tracked_files,
                )
            else:
                learned = learn_junit_timings(args.junit_files, args.working_directory)
                write_learned_timings(learned, args.output)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        print(
            f"learned_files={len(learned.durations)} unmapped_cases={learned.unmapped_cases} "
            f"skipped_cases={learned.skipped_cases}"
        )
        for file in learned.incomplete_files:
            print(f"Not learned, because these reports cover only part of it: {file}")
        return 0
    if args.command == "pools":
        try:
            pools = plan_runner_pools(args.shards, args.shards_per_runner)
        except ValueError as exc:
            parser.error(str(exc))
        payload = json.dumps([pool.model_dump() for pool in pools], separators=(",", ":"))
        if args.github_output:
            with args.github_output.open("a", encoding="utf-8") as output:
                output.write(f"count={len(pools)}\npools={payload}\n")
        print(payload)
        return 0
    if args.command == "canary-run":
        if args.output is not None and not args.prune_only:
            parser.error("--output requires --prune-only")
        if args.prune_only:
            return prune_canary(
                args.canary_file,
                pytest_args,
                collect_timeout_seconds=args.collect_timeout,
                stage_budget_seconds=args.stage_budget,
                output=args.output,
            )
        return run_canary(
            args.canary_file,
            pytest_args,
            collect_timeout_seconds=args.collect_timeout,
            stage_budget_seconds=args.stage_budget,
        )
    if args.command == "plan":
        from pytest_selective.pytest_sharding import load_durations, plan_shards, write_shard_files
        from pytest_selective.test_inventory import DEFAULT_TEST_FILE_PATTERNS

        if args.parallel_path and not args.exact_files:
            parser.error("--parallel-path requires --exact-files")
        cpu_plan = args.cpu_plan or args.output_dir / CPU_PLAN_NAME
        durations = load_durations(args.durations)
        split_files: dict[str, int] = {}
        if args.split_config:
            from pytest_selective.ci import LaneConfig

            if not args.exact_files:
                parser.error("--split-config requires --exact-files")
            try:
                split_files = LaneConfig.file_config_at(args.split_config).split_files
            except (OSError, ValueError) as exc:
                parser.error(f"--split-config: {exc}")
        shards = plan_shards(
            durations,
            args.test_root or [Path("tests")],
            args.shards,
            threshold=args.threshold,
            max_unit_tests=args.max_unit_tests,
            max_unit_files=args.max_unit_files,
            unknown_test_file_duration=args.unknown_test_file_duration,
            exact_files=args.exact_files,
            test_file_patterns=tuple(args.test_file_pattern) or DEFAULT_TEST_FILE_PATTERNS,
            split_files=split_files,
        )
        if args.cpu_plan and cpu_plan.resolve() in {
            (args.output_dir / f"group-{index}.txt").resolve() for index in range(1, len(shards) + 1)
        }:
            parser.error("--cpu-plan must be separate from the test manifests")
        write_shard_files(shards, args.output_dir)
        weights = [shard.duration for shard in shards]
        if args.parallel_path:
            from pytest_selective.pytest_sharding import discover_file_units

            # Exclude synthetic durations for unseen files. Selection stays with plan_shards.
            measured = discover_file_units(durations)
            eligible = {path.as_posix() for path in args.parallel_path}
            weights = []
            for shard in shards:
                share = {part.path: part.count for part in shard.parts}
                weights.append(sum(measured[path].duration / share.get(path, 1)
                                   for path in shard.paths if path in eligible and path in measured))
        cpu_plan.write_text(json.dumps(weights) + "\n", encoding="utf-8")
        for index, shard in enumerate(shards, start=1):
            print(f"shard={index} duration={shard.duration:.1f}s tests={shard.count} paths={len(shard.paths)}")
        for path, count in sorted({(part.path, part.count) for shard in shards for part in shard.parts}):
            print(f"split={path} parts={count}")
        total = sum(shard.duration for shard in shards)
        slowest = max((shard.duration for shard in shards), default=0.0)
        print(f"total={total:.1f}s slowest={slowest:.1f}s")
        return 0
    if args.command == "run-local":
        if args.cpu_budget is not None and args.cpu_budget < (args.last_shard or args.shards) - args.first_shard + 1:
            parser.error("--cpu-budget must cover every local shard")
        command = list(args.shard_command)
        if command[:1] == ["--"]:
            command = command[1:]
        if not command:
            parser.error("run-local requires a command after --")
        return run_local_shards(
            LocalShardRunConfig(
                shard_count=args.shards,
                first_shard=args.first_shard,
                last_shard=args.last_shard,
                command=command,
                adaptive_cpus=not args.no_adaptive_cpus,
                cpu_budget=args.cpu_budget,
                cpu_plan=args.cpu_plan,
                plan_dir=args.plan_dir,
                log_dir=args.log_dir,
                success_tail_lines=args.success_tail_lines,
                failure_tail_lines=args.failure_tail_lines,
                progress_interval_seconds=args.progress_interval_seconds,
            )
        )
    if args.command == "merge":
        from pytest_selective.pytest_sharding import merge_duration_files

        merged = merge_duration_files(args.input_files, args.output)
        print(f"merged_tests={len(merged)}")
        return 0

    if args.command == "junit":
        timings = summarize_junit_timings(args.junit_files)
        print(f"total_test_time={format_duration(timings.total_seconds)}")
        print(f"wall_time={format_duration(timings.wall_seconds)}")
        return 0

    if args.command == "slow":
        # Imported here: the Markdown helpers load the reporting package, which no other subcommand needs.
        from ci_esta.testing.slow_tests import review_slow_tests
        from ci_esta.testing.slow_tests_report import render_slow_tests

        try:
            review = review_slow_tests(args.junit_files, args.pytest_output, args.working_directory, args.limit)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        print(review.model_dump_json(indent=2) + "\n" if args.json else render_slow_tests(review), end="")
        return 0

    if args.command == "canary":
        plan = plan_failure_canary(
            args.junit_files,
            max_files=args.max_files,
            working_directory=args.working_directory,
        )
        write_failure_canary_file(plan, args.output)
        print(format_failure_canary_summary(plan))
        return 0

    summary = read_coverage_summary(args.coverage_xml)
    print(f"coverage_percent={summary.percent:.2f}")
    if summary.meets(args.fail_under):
        return 0
    print(f"coverage {summary.percent:.2f}% is below required {args.fail_under:.2f}%")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
