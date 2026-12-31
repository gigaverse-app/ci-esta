"""Markdown for `ci-esta-pytest slow`: what to read first, and what these times do not show."""

from __future__ import annotations

from collections.abc import Iterable
from functools import partial

from ci_esta.ci_observability.markdown import cell, code
from ci_esta.testing.slow_tests import Ranking, SetupReport, SlowTestReview
from ci_esta.timing import format_duration

GUIDE = "https://ci-esta.readthedocs.io/en/latest/docs/test-review/"
SETUP_UNKNOWN = """\
Not known: a JUnit report holds one time per test. Let pytest list each setup and teardown, and pass its output too:

```sh
pytest --junitxml=junit.xml --durations=0 --durations-min=0.1 > pytest.log
ci-esta-pytest slow junit.xml --pytest-output pytest.log
```

`--durations-min` needs pytest 6.1 or newer. An older one can leave it out: the list is only longer."""
INCOMPLETE = (
    "- The pytest output may not list every costly setup and teardown, so the real numbers can be higher. "
    "List all with `--durations=0 --durations-min=0.1`, and give the output of each run as its own file."
)

_time = partial(format_duration, style="precise")


def _table(*columns: str, rows: Iterable[tuple[str, ...]]) -> str:
    """A table whose first column holds untrusted names, and the others numbers."""
    lines = [columns, ("---", *["---:"] * (len(columns) - 1)), *((cell(code(name)), *rest) for name, *rest in rows)]
    return "\n".join(f"| {' | '.join(line)} |" for line in lines)


def _facts(review: SlowTestReview) -> str:
    facts = [
        "- For pytest, a time holds setup, call and teardown, or only the call with `junit_duration_report=call`. "
        "The report does not say which.",
        "- When tests run side by side, on workers or in shards, the wait shrinks by less than these times.",
        "- The first test that uses a shared fixture carries its setup, and can look slow for that reason alone.",
    ]
    if review.reports > 1:
        facts.append("- A case in several reports counts once, with the average of its times.")
    if review.failed_results or review.skipped_results:
        facts.append(f"- Left out: failed {review.failed_results:,} ({_time(review.failed_seconds)} recorded), "
                     f"skipped {review.skipped_results:,} ({_time(review.skipped_seconds)} recorded). "
                     "pytest's XML also calls an expected failure (xfail) skipped.")
    if review.untimed_results:
        facts.append(f"- Left out, because the report gives no usable time: {review.untimed_results:,}.")
    if review.cases_without_file:
        facts.append(f"- Not tied to a file: {review.cases_without_file:,} of {review.cases:,} cases, so they are "
                     'missing under "Slowest files". For pytest, run this command in pytest\'s root directory, '
                     'which its output names as "rootdir", or name it with `--working-directory`.')
    return "\n".join(facts)


def _ranking(column: str, ranking: Ranking, none: str = "None reaches both limits, so none stands out.",
             end: str = "Nothing else reaches both limits: stop here.") -> list[str]:
    if not ranking.rows:
        return [none]
    hidden = ranking.qualifying - len(ranking.rows)
    rest = (f"More that reach both limits: {hidden:,}. `--limit {ranking.qualifying}` shows them." if hidden else end)
    rows = ((row.name, f"{row.cases:,}", _time(row.seconds), _time(row.longest_seconds), f"{row.share:.1%}")
            for row in ranking.rows)
    return [_table(column, "Cases", "Total", "Longest case", "Share", rows=rows),
            f"Together: {ranking.share:.1%} of the test time. {rest}"]


def _setup(setup: SetupReport, costly: str, min_seconds: str) -> list[str]:
    if not setup.files:
        return [f"No setup or teardown of {costly} or more is listed.", *([] if setup.complete else [INCOMPLETE])]
    whole = setup.whole_run
    blocks = [
        f"Tests with a setup or teardown of {costly} or more: {whole.tests:,}, in {setup.files:,} "
        f"{'file' if setup.files == 1 else 'files'}. These take {_time(whole.seconds)}.",
        f"If the tests of each file could share them, that would save at most {_time(whole.repeated_seconds)}: all but "
        "the longest setup and the longest teardown of each file. "
        f"Listed: files that could save at least {min_seconds}.",
    ]
    if setup.rows:
        rows = ((row.name, f"{row.tests:,}", _time(row.seconds), _time(row.repeated_seconds)) for row in setup.rows)
        blocks.append(_table("File", "Tests", "Setup and teardown", "Could save at most", rows=rows))
    else:
        blocks.append("No file could save that much.")
    if hidden := setup.qualifying - len(setup.rows):
        blocks.append(f"More that reach the limit: {hidden:,}. `--limit {setup.qualifying}` shows them.")
    doubts = [
        "- **Nothing here shows that tests can share.** A shared thing can carry what one test leaves behind into the "
        "next. Read the fixture and its tests first.",
        "- A fixture that is already shared is set up again on each pytest-xdist worker, in each shard and in each run, "
        "so it can look repeated here. If only a few tests of a file have a costly setup, look at the fixture's scope first.",
    ]
    return [*blocks, "\n".join(doubts if setup.complete else [*doubts, INCOMPLETE])]


def render_slow_tests(review: SlowTestReview) -> str:
    """The whole report, ending in one line break."""
    second = f"{review.min_seconds:g} second"
    limits = f"Listed: at least {review.min_share:.0%} of the test time and at least {second}."
    untied = (f"Not known: {review.cases_without_file:,} of {review.cases:,} cases are not tied to a file, and no other "
              "file reaches both limits.", "Nothing else that is tied to a file reaches both limits.")
    return "\n\n".join([
        "# Where the test time goes",
        f"Test time: {_time(review.seconds)}. Cases: {review.cases:,}. Reports: {review.reports:,}.",
        _facts(review),
        "## Slowest tests", f"All cases of a parametrized test count together. {limits}",
        *_ranking("Test", review.tests),
        "## Slowest files", f"All tests of a file count together. {limits}",
        *_ranking("File", review.files, *(untied if review.cases_without_file else ())),
        "## Repeated setup",
        *(_setup(review.setup, f"{review.min_setup_seconds:g} seconds", second) if review.setup else [SETUP_UNKNOWN]),
        f"Next: [judge these tests]({GUIDE}). A time alone is no reason to change or remove a test.",
    ]) + "\n"
