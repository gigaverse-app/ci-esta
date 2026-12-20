"""CLI subcommands for Jog right-sizing advice and billing snapshots."""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, timedelta

import httpx

from ci_esta.ci_observability.enrichment.primitives import format_bytes
from ci_esta.ci_observability.providers.jog_api import (
    ACTIONABLE_ADVICE_KINDS,
    JogApiClient,
    load_jog_token,
)

JOG_TOKEN_HELP = (
    "ci-esta jog: no Jog token found. Set JOG_TOKEN in the environment or store an "
    "Authorization header file at ~/.config/jog/advice-ORG.header (or ~/.config/jog/ORG.header).\n"
    "Tokens are read from environment/header files only and never accepted as CLI arguments."
)


def _format_advice_table(repo: str, items: list) -> str:
    actionable = [item for item in items if item.kind in ACTIONABLE_ADVICE_KINDS]
    other = [item for item in items if item.kind not in ACTIONABLE_ADVICE_KINDS]
    lines = [f"Jog right-sizing advice for {repo} ({len(items)} jobs):"]
    if actionable:
        lines.append("")
        lines.append("| Job | Kind | Current | Suggested | Peak RAM | Summary |")
        lines.append("|---|---|---|---|--:|---|")
        for item in actionable:
            suggested = item.recommended_size or "—"
            lines.append(
                f"| {item.job_name} | {item.kind} | {item.size} | {suggested} | "
                f"{format_bytes(item.memory_peak_bytes)} | {item.title} |"
            )
    else:
        lines.append("No runner size changes advised.")
    if other:
        by_kind: dict[str, int] = {}
        for item in other:
            by_kind[item.kind] = by_kind.get(item.kind, 0) + 1
        summary = ", ".join(f"{count} {kind}" for kind, count in sorted(by_kind.items()))
        lines.append(f"\nUnchanged / waiting: {summary}.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ci-esta jog",
        description="Read Jog right-sizing advice and billing snapshots via https://usejog.com/api",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    advice = sub.add_parser("advice", help="Show 30-day Jog right-sizing recommendations for a repository")
    advice.add_argument("--repository", required=True, help="owner/repository")
    advice.add_argument("--goal", choices=["cost", "balanced", "speed"], default=None)
    advice.add_argument("--json", action="store_true")

    balance = sub.add_parser("balance", help="Show Jog balance, free minutes, and recent daily spend")
    balance.add_argument("--org", required=True, help="GitHub organization or user login on Jog")
    balance.add_argument("--days", type=int, default=7, help="Number of recent days of spend to fetch (0 disables)")
    balance.add_argument("--tz", default="UTC", help="IANA timezone name for daily grouping")
    balance.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)
    if args.subcommand == "advice":
        if "/" not in args.repository:
            print("ci-esta jog advice: --repository must be OWNER/NAME", file=sys.stderr)
            return 2
        org = args.repository.split("/", 1)[0]
        token = load_jog_token(org)
        if not token:
            print(JOG_TOKEN_HELP, file=sys.stderr)
            return 2
        try:
            with JogApiClient(token) as client:
                items = client.get_advice(org, args.repository, goal=args.goal)
        except (httpx.HTTPError, ValueError, ArithmeticError, TypeError) as error:
            print(f"ci-esta jog advice failed: {type(error).__name__}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps([item.model_dump(mode="json") for item in items], indent=2))
        else:
            print(_format_advice_table(args.repository, items))
        return 0

    token = load_jog_token(args.org)
    if not token:
        print(JOG_TOKEN_HELP, file=sys.stderr)
        return 2
    try:
        with JogApiClient(token) as client:
            snap = client.get_balance(args.org)
            daily = []
            if args.days > 0:
                today = date.today()
                start = today - timedelta(days=min(args.days, 93) - 1)
                daily = client.get_billing_days(
                    args.org,
                    from_date=start.isoformat(),
                    to_date=today.isoformat(),
                    tz=args.tz,
                )
    except (httpx.HTTPError, ValueError, ArithmeticError, TypeError) as error:
        print(f"ci-esta jog balance failed: {type(error).__name__}", file=sys.stderr)
        return 1
    if snap is None:
        print(f"ci-esta jog balance: account {args.org!r} not found or not accessible", file=sys.stderr)
        return 1
    if args.json:
        print(
            json.dumps(
                {
                    "balance": snap.model_dump(mode="json"),
                    "days": [day.model_dump(mode="json") for day in daily],
                },
                indent=2,
            )
        )
    else:
        print(f"Jog billing for {args.org} (as of {snap.now}):")
        print(
            f"  Available: ${snap.available_usd:.2f} "
            f"(balance ${snap.balance_usd:.2f}, running ${snap.running_usd:.2f}, held ${snap.held_usd:.2f})"
        )
        print(
            f"  Free 2-vCPU minutes: {snap.free_minutes_left:,} / {snap.free_minutes_month:,} left this month"
            + (f" (+ {snap.pocket_minutes_left:,} pocket)" if snap.pocket_minutes_left else "")
        )
        if daily:
            print("\n| Day | Charged (USD) | Charged jobs |")
            print("|---|--:|--:|")
            for day in daily:
                print(f"| {day.day} | ${day.charged_usd:.4f} | {day.jobs} |")
    return 0
