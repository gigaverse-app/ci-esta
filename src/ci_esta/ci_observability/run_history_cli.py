"""`ci-esta runs`: the runs of a period, with their jobs and steps, as JSON lines."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter
from typing import Any
from urllib.parse import urlsplit

import httpx

from ci_esta.ci_observability.github import GitHubActionsClient, GitHubGraphQLError, token_from_environment
from ci_esta.ci_observability.github_limits import GitHubRateLimitError, MeteredTransport
from ci_esta.ci_observability.models import GitHubRunJobsV1
from ci_esta.ci_observability.run_history import JobCache, JobDetail, RunHistoryCollector
from ci_esta.timing import parse_iso_utc

PROG = "ci-esta runs"
PERIOD_UNITS = {"m": "minutes", "h": "hours", "d": "days"}


def moment(value: str) -> datetime:
    """An ISO date or time, or a period before now such as 90m, 24h or 7d."""
    if match := re.fullmatch(r"(\d+)([mhd])", value):
        return datetime.now(timezone.utc) - timedelta(**{PERIOD_UNITS[match[2]]: int(match[1])})
    if (parsed := parse_iso_utc(value, assume_utc=True)) is None:
        raise argparse.ArgumentTypeError(f"{value!r} is not a period such as 24h or 7d, nor an ISO date or time")
    return parsed


def positive(value: str) -> int:
    if not value.isdecimal() or int(value) < 1:
        raise argparse.ArgumentTypeError(f"{value!r} is not a positive number")
    return int(value)


def default_cache() -> Path:
    return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "ci-esta" / "runs"


@contextmanager
def open_run_history_session(
    repository: str,
    token: str,
    api_url: str,
    cache_dir: Path,
    *,
    transport: httpx.BaseTransport | None = None,
    concurrency: int = 8,
    notify: Callable[[str], None] | None = None,
) -> Iterator[tuple[GitHubActionsClient, RunHistoryCollector, MeteredTransport]]:
    """Open a metered GitHub Actions client and cache-backed run-history collector sharing one cache layout."""
    meter = MeteredTransport(transport, notify=notify)
    client = GitHubActionsClient(repository, token, api_url, transport=meter)
    cache = JobCache(cache_dir / (urlsplit(api_url).hostname or "") / repository.lower())
    collector = RunHistoryCollector(client, cache, concurrency=concurrency, notify=notify)
    try:
        yield client, collector, meter
    finally:
        client.close()


def serialize_run_line(repository: str, item: GitHubRunJobsV1, *, include_jobs: bool = True) -> dict[str, Any]:
    """Serialize a collected run into the canonical `ci-esta runs` JSONL row shape."""
    row = item.model_dump(mode="json", exclude_unset=True, exclude=None if include_jobs else {"jobs"})
    return {"repository": repository, **row}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROG,
        description="Print the workflow runs of a period with their jobs, one JSON object per line. "
        "Reads 100 runs per request, so weeks of history are cheap. Finished runs are cached.",
    )
    parser.add_argument("--repository", required=True, help="owner/repository")
    choice = parser.add_argument_group("which runs")
    choice.add_argument("--since", type=moment, default="24h", metavar="WHEN",
                        help="Runs created since a period ago (90m, 24h, 7d) or an ISO date or time in UTC. Default: 24h")
    choice.add_argument("--until", type=moment, metavar="WHEN", help="Runs created up to then. Default: now")
    choice.add_argument("--workflow", metavar="FILE", help="Workflow file name, such as ci.yml. Default: every workflow")
    choice.add_argument("--event", help="Triggering event, such as pull_request or schedule")
    choice.add_argument("--branch", help="Head branch")
    choice.add_argument("--status", help="Status or conclusion, such as completed, failure or cancelled")
    choice.add_argument("--limit", type=positive, help="Only the newest N runs")
    choice.add_argument("--run-ids", metavar="FILE",
                        help="Read these run IDs instead, one per line; - reads standard input")
    level = parser.add_argument_group("how much about each run").add_mutually_exclusive_group()
    level.add_argument("--no-jobs", action="store_true", help="Only list the runs")
    level.add_argument("--steps", action="store_const", dest="detail", const=JobDetail.STEPS, default=JobDetail.JOBS,
                       help="Add every step, for about one GraphQL point per 50 jobs that ran")
    level.add_argument("--runners", action="store_const", dest="detail", const=JobDetail.RUNNERS,
                       help="Add steps, runner names and labels, queue time (created_at) and each job's run_attempt. "
                       "Only REST has these: at least one request per run, stated before it starts")
    parser.add_argument("--cache-dir", type=Path, default=default_cache(), help="Default: %(default)s")
    parser.add_argument("--concurrency", type=positive, default=8, help="Requests in flight. Default: %(default)s")
    parser.add_argument("--api-url", default="https://api.github.com")
    return parser


def main(argv: list[str] | None = None, *, transport: httpx.BaseTransport | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    filters = {name: getattr(args, name) for name in ("event", "branch", "status") if getattr(args, name)}
    if args.run_ids and (filters or args.workflow or args.until or args.limit):
        parser.error("--run-ids names the runs exactly; it cannot be combined with filters")
    token = token_from_environment(PROG)
    if token is None:
        return 2
    started = perf_counter()
    missing = 0
    with open_run_history_session(
        args.repository,
        token,
        args.api_url,
        args.cache_dir,
        transport=transport,
        concurrency=args.concurrency,
        notify=note,
    ) as (client, collector, meter):
        try:
            if args.run_ids:
                wanted = read_run_ids(args.run_ids)
                runs = collector.runs_by_id(wanted)
                missing = len(wanted) - len(runs)
            else:
                runs = client.runs_created_between(
                    args.since, args.until or datetime.now(timezone.utc), workflow=args.workflow, limit=args.limit,
                    concurrency=args.concurrency, **filters)
            if args.no_jobs:
                collected = [GitHubRunJobsV1(run=run, jobs=[]) for run in runs]
            else:
                if args.detail is JobDetail.RUNNERS and (needed := collector.uncached(runs, args.detail)):
                    left = f"{meter.remaining['core']} left" if "core" in meter.remaining else "allowance not read yet"
                    note(f"--runners will make at least {needed} REST requests ({left})")
                collected = collector.with_jobs(runs, args.detail)
        except (GitHubRateLimitError, GitHubGraphQLError, httpx.HTTPError, ValueError) as error:
            note(f"{error}\nNothing was printed. Runs already read are cached: the same command continues from there.")
            note(spend(meter, collector, perf_counter() - started))
            return 1
        for item in collected:
            print(json.dumps(serialize_run_line(args.repository, item, include_jobs=not args.no_jobs)))
        jobs = "" if args.no_jobs else f" ({collector.reused} from cache), {sum(len(item.jobs) for item in collected)} jobs"
        note(f"{len(runs)} runs{jobs}"
             + (f", {missing} not found" if missing else ""))
        note(spend(meter, collector, perf_counter() - started))
    return 0


def read_run_ids(source: str) -> list[int]:
    text = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
    return list(dict.fromkeys(int(line) for line in text.split()))


def spend(meter: MeteredTransport, collector: RunHistoryCollector, seconds: float) -> str:
    def left(resource: str) -> str:
        return f" ({meter.remaining[resource]} left)" if resource in meter.remaining else ""

    return (f"{meter.requests['core']} REST requests{left('core')}; {meter.requests['graphql']} GraphQL queries, "
            f"{collector.points} points{left('graphql')}; {seconds:.0f} s")


def note(message: str) -> None:
    print(f"{PROG}: {message}", file=sys.stderr, flush=True)
