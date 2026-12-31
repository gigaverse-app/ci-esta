"""`ci-esta waste`: avoidable runner time in the runs that `ci-esta runs` saved."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

from ci_esta.ci_observability.waste.code_history import GitReader
from ci_esta.ci_observability.waste.history import read_lines
from ci_esta.ci_observability.waste.models import Plan
from ci_esta.ci_observability.waste.render import render
from ci_esta.ci_observability.waste.report import analyze

PROG = "ci-esta waste"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="Rank the runner time that a change to the workflows would have avoided, over many saved runs. "
        "Reads local files only and changes nothing.",
    )
    parser.add_argument("files", nargs="+", metavar="FILE",
                        help="JSON lines of `ci-esta runs`; - reads standard input")
    parser.add_argument("--root", type=Path, metavar="PATH",
                        help="Git checkout of the repository, to compare the files of each run. Never fetches")
    parser.add_argument("--default-branch", metavar="NAME",
                        help="Default: read from the checkout, or from scheduled and workflow_run runs")
    parser.add_argument("--repository-private", choices=("true", "false"),
                        help="Whether the repository is private, when the runs do not say")
    parser.add_argument("--plan", choices=[plan.value for plan in Plan],
                        help="Estimate the bill of a private repository after this plan's included usage")
    parser.add_argument("--json", action="store_true", help="Print the report as JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    private = None if args.repository_private is None else args.repository_private == "true"
    try:
        report = analyze(
            read_lines(args.files, sys.stdin),
            reader=GitReader(args.root) if args.root else None,
            default_branch=args.default_branch,
            repository_private=private,
            plan=Plan(args.plan) if args.plan else None,
        )
    except subprocess.CalledProcessError as error:
        return _refuse(f"git failed: {(error.stderr or '').strip()}")
    except (OSError, ValueError) as error:
        return _refuse(str(error))
    print(report.model_dump_json(indent=2) if args.json else render(report), end="\n" if args.json else "")
    return 0


def _refuse(message: str) -> int:
    print(f"{PROG}: {message}", file=sys.stderr)
    return 2
