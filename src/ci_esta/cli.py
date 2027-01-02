"""Collect GitHub Actions timing evidence or render an existing report locally."""

from __future__ import annotations

import argparse
import subprocess
import sys
import tomllib
from collections.abc import Callable
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from ci_esta.ci_observability.action import ActionConfig, run
from ci_esta.ci_observability.github import token_from_environment
from ci_esta.ci_observability.models import ActionsJobGateSelectorV1, CiObservabilityReportV1, GateKind
from ci_esta.ci_observability.providers import PLUGINS, parse_plugins
from ci_esta.ci_observability.report import render_markdown, render_prometheus
from ci_esta.extras import requires_selection


def runtime_version() -> str:
    """Actions use checked-out source without installing this project's metadata."""
    try:
        return version("ci-esta")
    except PackageNotFoundError:
        project = Path(__file__).resolve().parents[2] / "pyproject.toml"
        if project.is_file():
            source = tomllib.loads(project.read_text())["project"]["version"]
            return f"{source} (source)"
        return "uninstalled source"


def _add_declaration_parser(
    commands: argparse._SubParsersAction[argparse.ArgumentParser],
    name: str,
    label: str,
) -> argparse.ArgumentParser:
    subparser = commands.add_parser(
        name,
        help=f"List {label} readers to declare, declarations no test reaches, and sidecars to merge",
    )
    subparser.add_argument("--repo", type=Path, default=Path("."))
    subparser.add_argument("--json", action="store_true")
    subparser.add_argument(
        "--strict",
        action="store_true",
        help="Also fail on declarations no test reaches and directories with several sidecars",
    )
    return subparser


def _run_declaration_report(command: str, run_report: Callable[[], int]) -> int:
    from ci_esta.testing.native.runner import failure

    try:
        return run_report()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"ci-esta {command}: {failure(error)}", file=sys.stderr)
        return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="CI-esta: GitHub Actions timing, cost estimates and evidence")
    parser.add_argument("--version", action="version", version=f"ci-esta {runtime_version()}")
    commands = parser.add_subparsers(dest="command", required=True)
    adoption = commands.add_parser("adoption", help="Read-only adoption inventory and suggestions; never changes CI")
    adoption.add_argument("--root", type=Path, default=Path("."))
    adoption.add_argument("--json", action="store_true")
    adoption.add_argument("--ignore", action="append", default=[], metavar="SUGGESTION_ID")
    audit = commands.add_parser("check-workflow", help="Validate aggregate gate wiring, and its lanes when jobs are selected")
    audit.add_argument("--workflow", type=Path, required=True)
    audit.add_argument("--lanes", type=Path, help="lane file; omitted, lanes are inferred from the workflows")
    audit.add_argument("--repo", type=Path, default=Path("."))
    audit.add_argument("--gate", default="Validation gate",
                       help="The aggregate job's exact name; keep an existing required check's name")
    declarations = _add_declaration_parser(commands, "bun-declarations", "Bun")
    declarations.add_argument("--root", action="append", default=[],
                              help="Only tests under this path; repeat for several. Default: every tracked test")
    declarations.add_argument("--bun", default="bun", help="Bun executable")
    cargo_declarations = _add_declaration_parser(commands, "cargo-declarations", "Cargo")
    cargo_declarations.add_argument("--units", choices=("tests", "all"), default="tests",
                                    help="Audit test readers (default) or compilation of all Cargo targets")
    cargo_declarations.add_argument("--manifest-path", default="Cargo.toml",
                                    help="Workspace Cargo.toml path relative to --repo")
    cargo_declarations.add_argument("--cargo-selective", default="cargo-selective",
                                    help="cargo-selective executable")
    cargo_declarations.add_argument(
        "--scaffold",
        action="store_true",
        help='Print conservative inputs: ["//**"] .gv-dependencies.yaml templates for undeclared readers',
    )
    collect = commands.add_parser("report", help="Read a GitHub Actions run and save JSON, Markdown and Prometheus")
    collect.add_argument("--repository", required=True, help="owner/repository")
    collect.add_argument("--run-id", required=True, type=int)
    collect.add_argument("--run-attempt", type=int, default=1)
    collect.add_argument("--commit-sha", default="")
    collect.add_argument("--gate", action="append", default=[], help="Exact required job name; repeat for multiple gates")
    collect.add_argument("--critical-path", action="store_true", help="Analyze source workflow dependencies as data")
    collect.add_argument("--work-selection-artifact", default="", help="Exact artifact name for provider-neutral work decisions")
    collect.add_argument("--lane-selection-artifact", default="", help="Exact artifact name for the pytest-selective lane plan")
    collect.add_argument("--test-selection-artifact", default="", help="Exact artifact name for pytest-selective explanations")
    collect.add_argument("--runner-pricing-plugins", type=parse_plugins, default="auto",
                         help="Comma-separated runner providers, auto for matched runner names, or empty to disable")
    collect.add_argument("--output-dir", type=Path, default=Path("ci-esta-report"))
    collect.add_argument("--api-url", default="https://api.github.com")
    render = commands.add_parser("render", help="Render a saved JSON report without network access")
    render.add_argument("report", type=Path)
    render.add_argument("--markdown", required=True, type=Path)
    render.add_argument("--prometheus", required=True, type=Path)
    diagnose = commands.add_parser(
        "diagnose",
        help="Compute structured per-phase CPU, duration and bottleneck diagnostics from a saved JSON report",
    )
    diagnose.add_argument("report", type=Path)
    diagnose.add_argument("--output", type=Path, default=None, help="Optional JSON output path; prints to stdout when omitted")
    diagnose.add_argument(
        "--phase-override",
        action="append",
        default=[],
        metavar="STEP=PHASE",
        help="Explicitly map a step name to setup, work, wait, teardown, or unknown; repeat for multiple steps",
    )
    commands.add_parser(
        "lanes", add_help=False, help="Show the lanes, where each came from, and why a plan runs or skips them"
    )
    commands.add_parser("retry", add_help=False,
                        help="Print the commands that rerun the pytest, Bun and Lake failures in a log")
    commands.add_parser("local-tests", add_help=False,
                        help="Run tests here and keep a report for the tested commit on a separate branch")
    commands.add_parser("queue", add_help=False,
                        help="Measure how long a job waits for a runner, restores caches and works")
    commands.add_parser("runs", add_help=False,
                        help="List the runs of a period with their jobs and steps, 100 runs per request")
    commands.add_parser("waste", add_help=False,
                        help="Rank avoidable runner time in saved runs: replaced, repeated and documentation-only work")
    commands.add_parser("sizing", add_help=False,
                        help="Analyze historical runner sizing, tradeoffs and ranked opportunities as JSON")
    for name, plugin in PLUGINS.items():
        if plugin.cli_help:
            commands.add_parser(name, add_help=False, help=plugin.cli_help)
    commands.add_parser("doctor", add_help=False,
                        help="Unified CI diagnosis: measured run waste, workflow bottlenecks, and adoption fixes")
    commands.add_parser("check-repo", add_help=False,
                        help="Run all static CI-esta workflow, policy, gate, and lanes-config checks before pushing")
    commands.add_parser("replay", add_help=False,
                        help="Simulate proposed lane/input reuse over saved history and detect hidden failures")
    commands.add_parser("init", add_help=False,
                        help="Generate CI-esta workflows or snippets (observer, evidence-reuse, weekly-checkpoint, ...)")
    commands.add_parser("add", add_help=False,
                        help="Alias for `ci-esta init <feature>` to scaffold a CI-esta capability")
    commands.add_parser("checkpoint", add_help=False, help="Install or dispatch scheduled full-validation workflows")
    if argv is None:
        argv = sys.argv[1:]
    if argv[:1] == ["doctor"]:
        from ci_esta.doctor import main as doctor

        return doctor(argv[1:])
    if argv[:1] == ["check-repo"]:
        from ci_esta.check_repo import main as check_repo

        return check_repo(argv[1:])
    if argv[:1] == ["replay"]:
        from ci_esta.replay import main as replay

        return replay(argv[1:])
    if argv[:1] == ["init"]:
        from ci_esta.scaffold import main as scaffold

        return scaffold(argv[1:], prog="ci-esta init", require_feature=False)
    if argv[:1] == ["add"]:
        from ci_esta.scaffold import main as scaffold

        return scaffold(argv[1:], prog="ci-esta add", require_feature=True)
    if argv[:1] == ["checkpoint"]:
        from ci_esta.checkpoint import main as checkpoint

        return checkpoint(argv[1:])
    if argv[:1] == ["retry"]:
        from ci_esta.retry import main as retry

        return retry(argv[1:])
    if argv[:1] == ["local-tests"]:
        from ci_esta.testing.local_tests import main as local_tests

        return local_tests(argv[1:])
    if argv[:1] == ["queue"]:
        from ci_esta.lean.queue_report import main as queue

        queue(argv[1:], lean=False)
        return 0
    if argv[:1] == ["runs"]:
        from ci_esta.ci_observability.run_history_cli import main as runs

        return runs(argv[1:])
    if argv[:1] == ["waste"]:
        from ci_esta.ci_observability.waste.cli import main as waste

        return waste(argv[1:])
    if argv[:1] == ["sizing"]:
        from ci_esta.ci_observability.sizing.cli import main as sizing

        return sizing(argv[1:])
    if argv and (plugin := PLUGINS.get(argv[0])) and plugin.cli_help:
        return plugin.cli(argv[1:])
    if argv[:1] == ["lanes"]:
        with requires_selection("ci-esta lanes"):
            from ci_esta.testing.lane_report import main as lanes

            return lanes(argv[1:])
    args = parser.parse_args(argv)
    if args.command == "adoption":
        from ci_esta.adoption import inspect
        from ci_esta.adoption import render as render_adoption
        try:
            report = inspect(args.root, ignore=set(args.ignore))
        except ValueError as error:
            print(f"ci-esta adoption: {error}", file=sys.stderr)
            return 2
        print(report.model_dump_json(indent=2) if args.json else render_adoption(report))
        return 0
    if args.command == "check-workflow":
        try:
            with requires_selection("ci-esta check-workflow"):
                from ci_esta.testing.workflow_adoption import check
                checked = check(args.workflow, args.lanes, args.repo, args.gate)
        except ValueError as error:
            print(f"{args.workflow}: {error}", file=sys.stderr)
            return 2
        print(checked)
        return 0
    if args.command == "bun-declarations":
        from ci_esta.testing.bun.declarations_report import report as declarations_report

        return _run_declaration_report(
            "bun-declarations",
            lambda: declarations_report(args.repo, args.root, args.bun, args.json, args.strict),
        )
    if args.command == "cargo-declarations":
        from ci_esta.testing.cargo.declarations_report import report as cargo_declarations_report

        return _run_declaration_report(
            "cargo-declarations",
            lambda: cargo_declarations_report(
                args.repo,
                args.manifest_path,
                args.cargo_selective,
                args.json,
                args.strict,
                units=args.units,
                scaffold=args.scaffold,
            ),
        )
    if args.command == "render":
        report = CiObservabilityReportV1.model_validate_json(args.report.read_bytes())
        for path, content in ((args.markdown, render_markdown(report)), (args.prometheus, render_prometheus(report))):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        return 0
    if args.command == "diagnose":
        from ci_esta.ci_observability.bottlenecks import StepPhase, analyze_report

        overrides: dict[str, StepPhase] = {}
        for item in args.phase_override:
            step_name, sep, raw_phase = item.partition("=")
            if not sep or not step_name:
                print(f"ci-esta diagnose: invalid --phase-override {item!r}; expected STEP=PHASE", file=sys.stderr)
                return 2
            try:
                overrides[step_name] = StepPhase(raw_phase.strip().lower())
            except ValueError:
                valid = ", ".join(phase.value for phase in StepPhase)
                print(f"ci-esta diagnose: unknown phase {raw_phase!r}; expected one of {valid}", file=sys.stderr)
                return 2
        report = CiObservabilityReportV1.model_validate_json(args.report.read_bytes())
        payload = analyze_report(report, step_phase_overrides=overrides).model_dump_json(indent=2) + "\n"
        if args.output is not None:
            args.output.parent.mkdir(parents=True, exist_ok=True)
            args.output.write_text(payload, encoding="utf-8")
        else:
            print(payload, end="")
        return 0
    token = token_from_environment("ci-esta report")
    if token is None:
        return 2
    return run(ActionConfig(
        repository=args.repository, github_token=token, api_url=args.api_url,
        run_id=args.run_id, run_attempt=args.run_attempt, commit_sha=args.commit_sha,
        pull_request_number=None,
        gate_selectors=[ActionsJobGateSelectorV1(kind=GateKind.ACTIONS_JOB, job_name=name) for name in args.gate],
        repository_signals=[], extensions={},
        report_output=args.output_dir / "ci-observability.json",
        markdown_output=args.output_dir / "ci-observability.md",
        prometheus_output=args.output_dir / "ci-observability.prom",
        post_sticky=False, append_summary=False,
        pricing_plugins=args.runner_pricing_plugins,
        analyze_critical_path=args.critical_path,
        work_selection_artifact=args.work_selection_artifact,
        lane_selection_artifact=args.lane_selection_artifact,
        test_selection_artifact=args.test_selection_artifact,
    ), datetime.now(timezone.utc))


if __name__ == "__main__":
    raise SystemExit(main())
