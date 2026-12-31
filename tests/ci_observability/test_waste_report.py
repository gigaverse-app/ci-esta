"""`ci-esta waste`: the whole report of the example runs, its Markdown, its bill and the command."""

import io
import json
import re
import shlex
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ci_esta.ci_observability.waste.models import Cause, Plan, WasteReportV1
from ci_esta.ci_observability.waste.render import render
from ci_esta.cli import main
from tests.ci_observability.waste_builders import (
    CI,
    EXAMPLE,
    HISTORY,
    UNREAD,
    D,
    F,
    FakeReader,
    amount,
    at,
    claims,
    groups,
    missing,
    one_run,
    replaced,
    report_of,
    run,
    save,
    work,
)

EXAMPLE_MARKDOWN = """\
# Wasted runner time in acme/shop

2026-12-01 10:00 to 2026-12-11 10:00 UTC (10.0 days): 7 runs, 9 jobs that ran.

| Amount | Runner time | Billed minutes | Estimated cost |
| --- | ---: | ---: | ---: |
| Used | 59m 45s | 61 | $0.37 |
| Used per 30 days | 2h 59m 15s | 183 | $1.10 |
| Fixes save up to | 30m 0s | 30 | $0.18 |
| Fixes save up to, per 30 days | 1h 30m 0s | 90 | $0.54 |

Costs are estimates from list prices, not a bill.

## What to fix, best first

| # | What was wasted | Workflow | Runs | Runner time | Billed minutes | Estimated cost | Example runs |
| ---: | --- | --- | ---: | ---: | ---: | ---: | --- |
| 1 | Same code again | `.github/workflows/ci.yml` | 1 | 10m 0s | 10 | $0.06 | 103 (102) |
| 2 | Only documentation changed | `.github/workflows/ci.yml` | 1 | 9m 0s | 9 | $0.05 | 104 |
| 3 | Replaced by a newer push | `.github/workflows/ci.yml` | 1 | 6m 0s | 6 | $0.04 | 101 (102) |
| 4 | Run for both push and pull request | `.github/workflows/ci.yml` | 1 | 5m 0s | 5 | $0.03 | 105 (106) |

Each minute is counted once: a row holds only what the rows above it leave. The run in brackets replaced the example, did the same work or came before it.

- **Same code again:** Let the job reuse the earlier pass when the files are the same: https://ci-esta.readthedocs.io/en/latest/docs/evidence-reuse/#reuse-after-a-merge
- **Only documentation changed:** Skip the workflow for these changes with `paths-ignore`. If its checks are required, skip its jobs instead: GitHub keeps waiting for a check whose workflow never started.
- **Replaced by a newer push:** Add a `concurrency` group with `cancel-in-progress: true`, so that a newer push stops the older run.
- **Run for both push and pull request:** Limit the `push` trigger to the default branch: the pull request runs cover the other branches.

What these runs cannot show:

- A saving is the most a fix can give. A cancel takes some seconds, and a job that decides to skip the rest still costs its own time.
- Every branch but the default one is taken as replaceable. Leave out branches where each run must finish, such as a release branch.
- A step can do something else on a push than on a pull request under the same name, or test only a part there. Check for that before you remove a run.
- A job can need documentation files, or publish them, without saying so in its name.
- Pull requests are taken to target the default branch.

## Worth a look, not counted above

| Group | Runs | Jobs | Runner time | Billed minutes | Estimated cost | Why it is not counted |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| Short jobs side by side | 1 | 2 | 45s | 2 | $0.01 | Each is under 30 seconds and rounds up to a minute. As one job per run they would take 1 fewer minutes, but they may be separate on purpose. |
"""


def example_report(**options):
    return report_of(*EXAMPLE, reader=FakeReader(), **options)


def test_example_report():
    """Used: 59 minutes of tests, 20 seconds of lint and 25 of format, so 61 billed minutes at $0.006."""
    report = example_report()
    assert (report.repository, report.private, report.default_branch) == ("acme/shop", True, "main")
    assert (report.runs, report.jobs, report.period.days) == (7, 9, 10.0)
    assert report.used == amount(3585, 61, "0.366")
    assert report.used_30_days == amount(10755, 183, "1.10")
    assert [(fix.rank, fix.workflow, fix.runs, fix.jobs, fix.saves) for fix in report.fixes] == [
        (1, CI, 1, 1, amount(600, 10, "0.060")), (2, CI, 1, 1, amount(540, 9, "0.054")),
        (3, CI, 1, 1, amount(360, 6, "0.036")), (4, CI, 1, 1, amount(300, 5, "0.030"))]
    assert claims(report) == [
        (Cause.SAME_CODE, 600, [(103, 102)]), (Cause.DOCUMENTATION_ONLY, 540, [(104, None)]),
        (Cause.SUPERSEDED, 360, [(101, 102)]), (Cause.DUPLICATE_TRIGGER, 300, [(105, 106)])]
    assert report.saving == amount(1800, 30, "0.180")
    assert report.saving_30_days == amount(5400, 90, "0.54")
    (short,) = report.worth_a_look
    assert (short.key, short.runs, short.jobs, short.amount, short.possible_minutes) == (
        "short_jobs", 1, 2, amount(45, 2, "0.012"), 1)
    assert (report.missing, report.bill) == ([], None)


def test_example_markdown():
    assert render(example_report()) == EXAMPLE_MARKDOWN


def test_example_without_a_checkout():
    report = report_of(*EXAMPLE, default_branch="main")
    assert claims(report) == [(Cause.SUPERSEDED, 360, [(101, 102)]), (Cause.DUPLICATE_TRIGGER, 300, [(105, 106)])]
    assert report.saving == amount(660, 11, "0.066")
    assert list(missing(report)) == ["checkout"]


def test_json_round_trip():
    report = example_report(plan=Plan.FREE)
    assert WasteReportV1.model_validate_json(report.model_dump_json()) == report
    assert report.schema_version == "ci-esta/run-waste/v1"


@pytest.mark.parametrize(("jobs", "possible"), [
    pytest.param([{}, {}], [1], id="side by side"),
    pytest.param([{"seconds": 30}, {}], [], id="30 seconds is not short"),
    pytest.param([{}, {"start": at("10:06:29")}], [], id="one after the other"),
    pytest.param([{}, {"start": at("10:08")}, {"start": at("10:08")}], [], id="after the first one of the run"),
    pytest.param([{}, {"labels": ["windows-latest"]}], [], id="other runners"),
    pytest.param([{"labels": UNREAD}, {"labels": UNREAD}], [], id="labels not read"),
])
def test_short_jobs(jobs, possible):
    """Two jobs of 29 seconds bill 2 minutes; as one job of 58 seconds they would bill 1."""
    report = report_of(one_run(*(work(**{"seconds": 29, "name": f"check {index}", **fields})
                                 for index, fields in enumerate(jobs))))
    assert [group.possible_minutes for group in report.worth_a_look] == possible


@pytest.mark.parametrize(("names", "expected"), [
    (["test (3.11)", "test (3.12)"], {"matrix_copies": (2, 120)}), (["Deploy (prod)"], {}),
])
def test_matrix_copies(names, expected):
    assert groups(report_of(one_run(*(work(60, name) for name in names)))) == expected


def test_failed_and_cancelled():
    report = report_of(one_run(
        work(60, "lint", conclusion="failure"), work(120, conclusion="timed_out"),
        work(60, "deploy", conclusion="cancelled")))
    assert groups(report) == {"failed": (2, 180), "cancelled": (1, 60)}
    assert report.fixes == []


def fetch(root):
    return (f"Run `git -C {shlex.quote(str(root))} fetch origin '+refs/heads/*:refs/remotes/origin/*' "
            "'+refs/pull/*/head:refs/remotes/origin/pull/*'`.")


JOB = work(60)


@pytest.mark.parametrize(("lines", "options", "fact", "detail", "remedy"), [
    ([{key: value for key, value in one_run().items() if key != "jobs"}], {}, "jobs", "1 of 1 runs",
     "Run `ci-esta runs` without `--no-jobs`."),
    ([one_run(JOB, work(60, "lint", labels=UNREAD))], {}, "labels", "1 of 2 jobs",
     "Collect them with `ci-esta runs --repository acme/shop --runners`."),
    ([one_run(JOB, work(60, "lint", steps=UNREAD))], {}, "steps", "1 of 2 jobs",
     "Collect them with `ci-esta runs --repository acme/shop --steps`."),
    ([one_run(JOB, work(60, "lint", run_attempt=UNREAD), run_attempt=2)], {}, "attempts", "1 of 2 jobs",
     "Collect them with `ci-esta runs --repository acme/shop --runners`."),
    ([one_run(JOB)], {}, "default_branch", "The default branch is unknown", "Add `--default-branch NAME`."),
    ([one_run(JOB)], {}, "checkout", "No checkout was given", "Add `--root PATH` with a full clone."),
    ([one_run(JOB)], {"reader": FakeReader(root=Path("/my repo"), tips={})}, "default_tip",
     "The checkout has no branch `main`", fetch(Path("/my repo"))),
    (EXAMPLE, {"reader": FakeReader(history={sha: item for sha, item in HISTORY.items() if sha != D})}, "commits",
     "1 of 6 commits", fetch(Path("/repo"))),
], ids=["jobs", "labels", "steps", "attempts", "default_branch", "checkout", "default_tip", "commits"])
def test_missing_facts_name_their_command(lines, options, fact, detail, remedy):
    found = missing(report_of(*lines, **options))[fact]
    assert found.detail.startswith(detail)
    assert found.remedy == remedy


def test_unknown_runner_price():
    report = report_of(one_run(work(60, labels=["self-hosted"])))
    assert report.used == amount(60, 1, None, complete=False)
    assert missing(report)["prices"].detail.startswith("1 of 1 jobs")


# The bill


def billed(*jobs, days=10, **options):
    """A run with the jobs and an empty one, by default ten days apart: 30 days cost three times as much."""
    later = at("10:00") + timedelta(days=days)
    return report_of(one_run(*jobs), run(2, "push", "main", F, later), **options).bill


#: 100 minutes at $0.062, so $18.60 in 30 days, and 10 larger ones at $0.077, so $2.31.
STANDARD = work(6000, labels=["macos-latest"])
LARGER = work(600, "large", labels=["macos-latest-large"])


@pytest.mark.parametrize(("jobs", "plan", "included", "estimate"), [
    ([STANDARD], Plan.TEAM, "18.00", "0.60"),
    ([STANDARD], Plan.FREE, "12.00", "6.60"),
    ([STANDARD], Plan.ENTERPRISE, "300.00", "0.00"),
    # The allowance covers the standard runner alone.
    ([STANDARD, LARGER], Plan.ENTERPRISE, "300.00", "2.31"),
])
def test_plan(jobs, plan, included, estimate):
    bill = billed(*jobs, plan=plan)
    assert (bill.plan, bill.included_usd, bill.estimated_usd) == (plan, Decimal(included), Decimal(estimate))
    assert (f"plan's ${included} of included usage, the estimated bill for 30 days is ${estimate}. "
            "This assumes that no other repository uses the allowance") in bill.note


def test_plan_with_an_unknown_cost_is_a_lower_bound():
    bill = billed(STANDARD, work(60, "lint", labels=UNREAD), plan=Plan.TEAM)
    assert "the estimated bill for 30 days is at least $0.60. " in bill.note


@pytest.mark.parametrize(("jobs", "options", "note"), [
    pytest.param([STANDARD], {"repository_private": False},
                 "plan's included usage is for private repositories, so no bill is estimated.", id="public"),
    pytest.param([STANDARD], {"days": 5}, "The runs cover fewer than 6 days, so no bill is estimated.", id="5 days"),
    pytest.param([work(6000, labels=UNREAD)], {}, "The cost of these runs is unknown, so no bill is estimated.",
                 id="no labels"),
])
def test_plan_without_an_estimate(jobs, options, note):
    bill = billed(*jobs, plan=Plan.TEAM, **options)
    assert bill.estimated_usd is None
    assert bill.note.endswith(note)


# Markdown


@pytest.mark.parametrize(("lines", "present", "absent"), [
    pytest.param([one_run(JOB)], "\nNo avoidable runner time was found in what could be checked.\n",
                 "What was wasted", id="no fixes"),
    pytest.param([one_run(JOB)], "\nThe runs cover fewer than 6 days, too few to say what 30 days would use.\n",
                 "per 30 days", id="short period"),
    pytest.param([one_run(JOB, work(60, "lint", labels=UNREAD))], "| at least $0.01 |", "unknown |",
                 id="incomplete cost"),
    pytest.param([one_run(work(60, labels=UNREAD))], "| Used | 1m 0s | 1 | unknown |", "Costs are estimates",
                 id="unknown cost"),
    pytest.param([one_run(JOB, repository={"id": 1, "private": False})],
                 " Standard GitHub runners are free in a public repository.\n", "Left out", id="public"),
    pytest.param([one_run(JOB), run(2, "push", "main", F, at("10:00"), status="queued", conclusion=None)],
                 " Left out: 1 unfinished runs.\n", "Dependabot", id="unfinished run"),
    pytest.param([one_run(JOB)],
                 "\n## Not checked\n\n- The default branch is unknown, so replaced pushes, runs for both push and pull "
                 "request, and pull request code were not checked. Add `--default-branch NAME`.\n",
                 "Worth a look", id="missing fact"),
])
def test_render_edge_texts(lines, present, absent):
    text = render(report_of(*lines))
    assert present in text
    assert absent not in text


def test_render_escapes_names():
    """A workflow file may hold the characters that end a table cell or a code span."""
    text = render(report_of(*replaced(1, work(60), path=".github/workflows/a|b`c.yml")))
    header, _, row = (line for line in text.splitlines() if re.match(r"\| (#|---:|1) \|", line))
    assert "a\\|b`c.yml" in row
    assert len(re.findall(r"(?<!\\)\|", row)) == len(re.findall(r"(?<!\\)\|", header))


# The command


@pytest.fixture
def example_file(tmp_path):
    return save(tmp_path / "runs.jsonl", EXAMPLE)


def test_command_prints_markdown_and_json(example_file, capsys):
    assert main(["waste", example_file]) == 0
    assert capsys.readouterr().out.startswith("# Wasted runner time in acme/shop\n")
    assert main(["waste", example_file, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["repository"] == "acme/shop"


@pytest.mark.parametrize("arguments", [
    pytest.param(["missing.jsonl"], id="missing file"),
    pytest.param(["bad.jsonl"], id="bad line"),
    pytest.param(["runs.jsonl", "no-zone.jsonl"], id="time without a zone"),
    pytest.param(["-"], id="nothing on standard input"),
    pytest.param(["runs.jsonl", "--root", "empty"], id="no checkout"),
])
def test_command_errors(arguments, example_file, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("sys.stdin", io.StringIO())
    (tmp_path / "bad.jsonl").write_text("{}\n", encoding="utf-8")
    save(tmp_path / "no-zone.jsonl", [one_run(JOB, created_at="2026-12-01T10:00:00")])
    (tmp_path / "empty").mkdir()
    assert main(["waste", *arguments]) == 2
    output = capsys.readouterr()
    assert output.err.startswith("ci-esta waste: ")
    assert output.out == ""


@pytest.mark.parametrize(("arguments", "code"), [(["--help"], 0), (["waste", "runs.jsonl", "--plan", "gold"], 2)])
def test_help_lists_the_command(arguments, code, capsys):
    with pytest.raises(SystemExit) as stopped:
        main(arguments)
    output = capsys.readouterr()
    assert stopped.value.code == code
    assert re.search(r"^    waste\b" if code == 0 else "ci-esta waste: error: .*--plan", output.out + output.err, re.M)


def test_plan_option_reaches_the_report(example_file, capsys):
    assert main(["waste", example_file, "--plan", "free", "--json"]) == 0
    bill = json.loads(capsys.readouterr().out)["bill"]
    assert (Decimal(bill["estimated_usd"]), Decimal(bill["included_usd"])) == (0, 12)
