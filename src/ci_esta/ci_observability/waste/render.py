"""The waste report as Markdown."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timezone

from ci_esta.ci_observability.markdown import cell, code, inline
from ci_esta.ci_observability.waste.amounts import dollars
from ci_esta.ci_observability.waste.causes import TITLES
from ci_esta.ci_observability.waste.models import AmountV1, FixV1, WasteReportV1
from ci_esta.timing import format_duration

AMOUNT_COLUMNS = "Runner time | Billed minutes | Estimated cost"


def render(report: WasteReportV1) -> str:
    return "\n\n".join([*_usage(report), *_fixes(report), *_worth_a_look(report), *_not_checked(report)]) + "\n"


def _usage(report: WasteReportV1) -> Iterator[str]:
    yield f"# Wasted runner time in {inline(report.repository)}"
    period = report.period
    yield (f"{_moment(period.first_run_at)} to {_moment(period.last_run_at)} UTC ({period.days:,.1f} days): "
           f"{report.runs:,} runs, {report.jobs:,} jobs that ran.{_left_out(report)}")
    rows = [("Used", report.used), ("Used per 30 days", report.used_30_days), ("Fixes save up to", report.saving),
            ("Fixes save up to, per 30 days", report.saving_30_days)]
    yield "\n".join([f"| Amount | {AMOUNT_COLUMNS} |", "| --- | ---: | ---: | ---: |",
                     *(f"| {name} | {_cells(amount)} |" for name, amount in rows if amount)])
    if report.used_30_days is None:
        yield "The runs cover fewer than 6 days, too few to say what 30 days would use."
    if report.used.estimated_cost_usd is not None:
        free = " Standard GitHub runners are free in a public repository." if report.private is False else ""
        yield f"Costs are estimates from list prices, not a bill.{free}"
    if report.bill:
        yield report.bill.note


def _left_out(report: WasteReportV1) -> str:
    counts = [(report.unfinished_runs, "unfinished runs"),
              (report.unbilled_runs, "runs of Dependabot updates or Pages that GitHub does not bill")]
    named = ", ".join(f"{count:,} {what}" for count, what in counts if count)
    return f" Left out: {named}." if named else ""


def _fixes(report: WasteReportV1) -> Iterator[str]:
    yield "## What to fix, best first"
    if not report.fixes:
        yield "No avoidable runner time was found in what could be checked."
        return
    yield "\n".join([f"| # | What was wasted | Workflow | Runs | {AMOUNT_COLUMNS} | Example runs |",
                     "| ---: | --- | --- | ---: | ---: | ---: | ---: | --- |",
                     *map(_fix_row, report.fixes)])
    yield ("Each minute is counted once: a row holds only what the rows above it leave. The run in brackets replaced "
           "the example, did the same work or came before it.")
    advice = {fix.cause: fix.advice for fix in report.fixes}
    yield "\n".join(f"- **{TITLES[cause]}:** {text}" for cause, text in advice.items())
    yield "What these runs cannot show:"
    yield "\n".join(f"- {limit}" for limit in report.limits)


def _fix_row(fix: FixV1) -> str:
    examples = ", ".join(f"{example.run_id}" + (f" ({example.related_run_id})" if example.related_run_id else "")
                         for example in fix.examples)
    return (f"| {fix.rank} | {TITLES[fix.cause]} | {cell(code(fix.workflow))} | {fix.runs:,} | {_cells(fix.saves)} "
            f"| {examples} |")


def _worth_a_look(report: WasteReportV1) -> Iterator[str]:
    if report.worth_a_look:
        yield "## Worth a look, not counted above"
        yield "\n".join([f"| Group | Runs | Jobs | {AMOUNT_COLUMNS} | Why it is not counted |",
                         "| --- | ---: | ---: | ---: | ---: | ---: | --- |",
                         *(f"| {group.title} | {group.runs:,} | {group.jobs:,} | {_cells(group.amount)} "
                           f"| {group.reason} |" for group in report.worth_a_look)])


def _not_checked(report: WasteReportV1) -> Iterator[str]:
    if report.missing:
        yield "## Not checked"
        yield "\n".join(f"- {fact.detail}" + (f" {fact.remedy}" if fact.remedy else "") for fact in report.missing)


def _cells(amount: AmountV1) -> str:
    cost = amount.estimated_cost_usd
    price = "unknown" if cost is None else dollars(cost, amount.cost_complete)
    return f"{format_duration(amount.runner_seconds)} | {amount.billed_minutes:,} | {price}"


def _moment(value: datetime) -> str:
    return f"{value.astimezone(timezone.utc):%Y-%m-%d %H:%M}"
