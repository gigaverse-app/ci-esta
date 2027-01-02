"""The slowest tests and repeated setup, read from recorded pytest and Bun times."""

import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from ci_esta.testing.cli import main
from ci_esta.testing.slow_tests import review_slow_tests
from ci_esta.testing.slow_tests_report import render_slow_tests
from ci_esta.timing import format_duration

pytestmark = pytest.mark.usefixtures("checkout")

SHOP, ORDERS, FAST = "tests.test_shop", "tests.test_orders", "tests.test_fast"
BUN_FILE = "web/src/cart.test.ts"
HEADER = "============ slowest durations ============"
RULE = "==========================================="

EXAMPLE_CASES = [
    (SHOP, "test_total[EUR]", "3.000"),
    (SHOP, "test_total[USD]", "5.000"),
    (f"{SHOP}.TestCart", "test_adds", "4.000"),
    (ORDERS, "test_sent", "6.000"),
    (ORDERS, "test_kept", "0.500"),
    (FAST, "test_quick", "0.900"),
    (FAST, "test_tiny", "0.600"),
    (SHOP, "test_broken", "30.000", "failure"),
    (FAST, "test_later", "0.000", "skipped"),
]

# The first and the last time stand outside the list, so they must not be read.
EXAMPLE_OUTPUT = """\
8.00s setup    tests/test_shop.py::printed_before
============================= slowest durations ==============================
5.60s call     tests/test_orders.py::test_sent
2.00s setup    tests/test_shop.py::test_total[EUR]
1.50s setup    tests/test_shop.py::test_total[USD]
1.20s setup    tests/test_shop.py::TestCart::test_adds
0.50s teardown tests/test_shop.py::test_total[EUR]
0.40s teardown tests/test_shop.py::test_total[USD]
0.30s setup    tests/test_orders.py::test_sent
0.20s setup    tests/test_orders.py::test_kept
0.09s setup    tests/test_fast.py::test_quick

(12 durations < 0.05s hidden.)
=========================== short test summary info ============================
9.00s setup    tests/test_shop.py::printed_after
"""

EXAMPLE_JSON = {"reports": 1, "cases": 7, "seconds": 20.0,
 "failed_results": 1, "failed_seconds": 30.0, "skipped_results": 1, "skipped_seconds": 0.0,
 "untimed_results": 0, "cases_without_file": 0,
 "min_share": 0.01, "min_seconds": 1.0, "min_setup_seconds": 0.1,
 "tests": {"qualifying": 3, "share": 0.9, "rows": [
   {"name": "tests/test_shop.py::test_total", "cases": 2, "seconds": 8.0, "longest_seconds": 5.0, "share": 0.4},
   {"name": "tests/test_orders.py::test_sent", "cases": 1, "seconds": 6.0, "longest_seconds": 6.0, "share": 0.3},
   {"name": "tests/test_shop.py::TestCart::test_adds", "cases": 1, "seconds": 4.0, "longest_seconds": 4.0, "share": 0.2}]},
 "files": {"qualifying": 3, "share": 1.0, "rows": [
   {"name": "tests/test_shop.py", "cases": 3, "seconds": 12.0, "longest_seconds": 5.0, "share": 0.6},
   {"name": "tests/test_orders.py", "cases": 2, "seconds": 6.5, "longest_seconds": 6.0, "share": 0.325},
   {"name": "tests/test_fast.py", "cases": 2, "seconds": 1.5, "longest_seconds": 0.9, "share": 0.075}]},
 "setup": {"complete": True, "files": 2, "qualifying": 1,
   "whole_run": {"name": "whole run", "tests": 5, "seconds": 6.1, "repeated_seconds": 3.3},
   "rows": [{"name": "tests/test_shop.py", "tests": 3, "seconds": 5.6, "repeated_seconds": 3.1}]}}

EXAMPLE_MARKDOWN = """\
# Where the test time goes

Test time: 20.00s. Cases: 7. Reports: 1.

- For pytest, a time holds setup, call and teardown, or only the call with `junit_duration_report=call`. The report does not say which.
- When tests run side by side, on workers or in shards, the wait shrinks by less than these times.
- The first test that uses a shared fixture carries its setup, and can look slow for that reason alone.
- Left out: failed 1 (30.00s recorded), skipped 1 (0.00s recorded). pytest's XML also calls an expected failure (xfail) skipped.

## Slowest tests

All cases of a parametrized test count together. Listed: at least 1% of the test time and at least 1 second.

| Test | Cases | Total | Longest case | Share |
| --- | ---: | ---: | ---: | ---: |
| `tests/test_shop.py::test_total` | 2 | 8.00s | 5.00s | 40.0% |
| `tests/test_orders.py::test_sent` | 1 | 6.00s | 6.00s | 30.0% |
| `tests/test_shop.py::TestCart::test_adds` | 1 | 4.00s | 4.00s | 20.0% |

Together: 90.0% of the test time. Nothing else reaches both limits: stop here.

## Slowest files

All tests of a file count together. Listed: at least 1% of the test time and at least 1 second.

| File | Cases | Total | Longest case | Share |
| --- | ---: | ---: | ---: | ---: |
| `tests/test_shop.py` | 3 | 12.00s | 5.00s | 60.0% |
| `tests/test_orders.py` | 2 | 6.50s | 6.00s | 32.5% |
| `tests/test_fast.py` | 2 | 1.50s | 0.90s | 7.5% |

Together: 100.0% of the test time. Nothing else reaches both limits: stop here.

## Repeated setup

Tests with a setup or teardown of 0.1 seconds or more: 5, in 2 files. These take 6.10s.

If the tests of each file could share them, that would save at most 3.30s: all but the longest setup and the longest teardown of each file. Listed: files that could save at least 1 second.

| File | Tests | Setup and teardown | Could save at most |
| --- | ---: | ---: | ---: |
| `tests/test_shop.py` | 3 | 5.60s | 3.10s |

- **Nothing here shows that tests can share.** A shared thing can carry what one test leaves behind into the next. Read the fixture and its tests first.
- A fixture that is already shared is set up again on each pytest-xdist worker, in each shard and in each run, so it can look repeated here. If only a few tests of a file have a costly setup, look at the fixture's scope first.

Next: [judge these tests](https://ci-esta.readthedocs.io/en/latest/docs/test-review/). A time alone is no reason to change or remove a test.
"""


def junit(path, *cases, file=None):
    """Write a report. A case is (classname, name, time) with an optional child; None leaves an attribute out."""
    root = ET.Element("testsuites")
    suite = ET.SubElement(root, "testsuite", name="pytest")
    for classname, name, time, *children in cases:
        values = {"classname": classname, "name": name, "time": time, "file": file}
        case = ET.SubElement(suite, "testcase", {key: str(value) for key, value in values.items() if value is not None})
        for child in children:
            ET.SubElement(case, child)
    ET.ElementTree(root).write(path, encoding="utf-8")
    return path


def pytest_output(path, *lines):
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def review(*reports, output=None, file=None, limit=20):
    """Review reports, each a list of cases, with the lines of one pytest output."""
    paths = [junit(Path(f"junit-{number}.xml"), *cases, file=file) for number, cases in enumerate(reports, 1)]
    outputs = [] if output is None else [pytest_output(Path("pytest.log"), *output)]
    return review_slow_tests(paths, outputs, limit=limit)


def review_setup(*output, limit=20):
    """Review one pytest output beside any valid report."""
    return review([(SHOP, "test_a", 2.0)], output=output, limit=limit)


def rows(ranking):
    return [(row.name, row.cases, row.seconds, row.longest_seconds, row.share) for row in ranking.rows]


def only_name(reviewed):
    [row] = reviewed.tests.rows
    return row.name


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    (tmp_path / "tests").mkdir()
    for name in ("shop", "orders", "fast"):
        (tmp_path / "tests" / f"test_{name}.py").touch()
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.fixture
def example(checkout):
    log = checkout / "pytest.log"
    log.write_text(EXAMPLE_OUTPUT, encoding="utf-8")
    return junit(checkout / "junit.xml", *EXAMPLE_CASES), log


@pytest.fixture
def slow(capsys):
    """Run the command and return what it prints."""

    def run(*arguments):
        assert main(["slow", *map(str, arguments)]) == 0
        return capsys.readouterr().out

    return run


def test_json_gives_the_whole_review(checkout, example, slow):
    def contents():
        return {path: path.read_bytes() for path in checkout.rglob("*") if path.is_file()}

    report, log = example
    before = contents()

    assert json.loads(slow(report, "--pytest-output", log, "--json")) == EXAMPLE_JSON
    assert contents() == before


def test_text_is_the_default(example, slow):
    report, log = example
    assert slow(report, "--pytest-output", log) == EXAMPLE_MARKDOWN


def test_without_pytest_output_setup_is_unknown(example, slow):
    report, _ = example
    assert json.loads(slow(report, "--json"))["setup"] is None
    text = slow(report)
    assert "Not known: a JUnit report holds one time per test." in text
    assert "pytest --junitxml=junit.xml --durations=0 --durations-min=0.1 > pytest.log" in text
    assert "ci-esta-pytest slow junit.xml --pytest-output pytest.log" in text
    assert "Could save at most" not in text


def test_a_repeated_run_is_averaged_not_added():
    reviewed = review(
        [(SHOP, "test_a", 2.0), (ORDERS, "test_b", 3.0)],
        [(SHOP, "test_a", 4.0), (FAST, "test_c", 4.0)],
    )
    assert (reviewed.reports, reviewed.cases, reviewed.seconds) == (2, 3, 10.0)
    assert [(row.name, row.cases, row.seconds, row.share) for row in reviewed.tests.rows] == [
        ("tests/test_fast.py::test_c", 1, 4.0, 0.4),
        ("tests/test_orders.py::test_b", 1, 3.0, 0.3),
        ("tests/test_shop.py::test_a", 1, 3.0, 0.3),
    ]
    assert "counts once, with the average of its times" in render_slow_tests(reviewed)


def test_shards_add_up_the_cases_of_one_function():
    reviewed = review([(SHOP, "test_total[EUR]", 3.0)], [(SHOP, "test_total[USD]", 5.0)])
    assert rows(reviewed.tests) == [("tests/test_shop.py::test_total", 2, 8.0, 5.0, 1.0)]


def test_equal_cases_in_one_report_both_count():
    reviewed = review([(SHOP, "test_a", 2.0), (SHOP, "test_a", 3.0)])
    assert rows(reviewed.tests) == [("tests/test_shop.py::test_a", 2, 5.0, 3.0, 1.0)]


def test_a_failed_attempt_does_not_change_the_passing_time():
    reviewed = review([(SHOP, "test_a", 40.0, "failure")], [(SHOP, "test_a", 2.0)])
    assert reviewed.seconds == 2.0
    assert rows(reviewed.tests) == [("tests/test_shop.py::test_a", 1, 2.0, 2.0, 1.0)]
    assert (reviewed.failed_results, reviewed.failed_seconds) == (1, 40.0)


@pytest.mark.parametrize(
    ("child", "left_out"),
    [
        ("error", "failed 1 (0.50s recorded), skipped 0 (0.00s recorded)"),
        ("skipped", "failed 0 (0.00s recorded), skipped 1 (0.50s recorded)"),
    ],
)
def test_a_result_that_did_not_pass_is_left_out_by_its_kind(child, left_out):
    reviewed = review([(SHOP, "test_a", 2.0), (SHOP, "test_b", 0.5, child)])
    assert (reviewed.cases, reviewed.seconds) == (1, 2.0)
    assert f"- Left out: {left_out}." in render_slow_tests(reviewed)


@pytest.mark.parametrize(
    ("seconds", "total", "listed"),
    [
        pytest.param(1.0, 100, True, id="exactly-both-limits"),
        pytest.param(0.99, 50, False, id="under-a-second"),
        pytest.param(1.9, 200, False, id="under-one-percent"),
        pytest.param(2.0, 200, True, id="exactly-one-percent"),
    ],
)
def test_both_limits_decide_what_is_listed(seconds, total, listed):
    reviewed = review([(SHOP, "test_a", seconds), (ORDERS, "test_rest", total - seconds)])
    assert reviewed.seconds == total
    assert ("tests/test_shop.py::test_a" in [row.name for row in reviewed.tests.rows]) is listed


def test_small_cases_that_add_up_to_the_limit_are_listed():
    reviewed = review([*((SHOP, f"test_a[{number}]", 0.1) for number in range(10)), (ORDERS, "test_rest", 9.0)])
    assert ("tests/test_shop.py::test_a", 10, 1.0, 0.1, 0.1) in rows(reviewed.tests)


def test_limit_cuts_the_rows_and_says_so(example, slow):
    report, _ = example
    tests = json.loads(slow(report, "--limit", 1, "--json"))["tests"]
    assert tests == {"qualifying": 3, "share": 0.4, "rows": EXAMPLE_JSON["tests"]["rows"][:1]}
    assert (
        "Together: 40.0% of the test time. More that reach both limits: 2. `--limit 3` shows them."
        in slow(report, "--limit", 1)
    )


def test_an_even_suite_has_no_slow_test():
    reviewed = review([(SHOP, f"test_{number}", 0.5) for number in range(200)])
    assert (reviewed.tests.rows, reviewed.tests.qualifying) == ([], 0)
    assert rows(reviewed.files) == [("tests/test_shop.py", 200, 100.0, 0.5, 1.0)]
    assert "None reaches both limits, so none stands out." in render_slow_tests(reviewed)


@pytest.mark.parametrize(
    ("name", "function"),
    [
        pytest.param("test_a[x::y]", "test_a", id="colons"),
        pytest.param("test_a[a[b] c]", "test_a", id="brackets"),
        pytest.param("test_a[line\nbreak]", "test_a", id="line-break"),
        pytest.param("test_a@db", "test_a", id="group"),
        pytest.param("test_a[x]@db", "test_a", id="parameter-and-group"),
        pytest.param("shop.cart.total", "shop.cart.total", id="doctest"),
    ],
)
def test_parameters_and_groups_are_not_part_of_the_function(name, function):
    assert only_name(review([(SHOP, name, 2.0)])) == f"tests/test_shop.py::{function}"


@pytest.mark.parametrize(
    ("classname", "file", "name"),
    [
        pytest.param(SHOP, None, "tests/test_shop.py::test_a", id="module"),
        pytest.param(f"{SHOP}.TestA.TestB", None, "tests/test_shop.py::TestA::TestB::test_a", id="nested-class"),
        pytest.param("unit-tests.test_x", "unit-tests/test_x.py", "unit-tests/test_x.py::test_a", id="declared-file"),
        pytest.param("tests.test_gone", r"tests\test_gone.py", "tests/test_gone.py::test_a", id="windows-path"),
        pytest.param("x", "../x.py", "x::test_a", id="outside-the-checkout"),
    ],
)
def test_a_case_is_tied_to_its_file(classname, file, name):
    assert only_name(review([(classname, "test_a", 2.0)], file=file)) == name


def test_cases_without_a_file_are_named_and_still_count():
    reviewed = review([(SHOP, "test_a", 3.0), ("elsewhere.test_x", "test_b", 1.0)])
    assert reviewed.cases_without_file == 1
    assert rows(reviewed.files) == [("tests/test_shop.py", 1, 3.0, 3.0, 0.75)]
    assert ("elsewhere.test_x::test_b", 1, 1.0, 1.0, 0.25) in rows(reviewed.tests)
    assert "Not tied to a file: 1 of 2 cases" in render_slow_tests(reviewed)


@pytest.mark.parametrize(
    ("tied", "ending"),
    [
        pytest.param([], "Not known: 1 of 1 cases are not tied to a file, and no other file reaches both limits.",
                     id="nothing-tied"),
        pytest.param([(SHOP, "test_a", 0.5)],
                     "Not known: 1 of 2 cases are not tied to a file, and no other file reaches both limits.",
                     id="only-a-quick-file"),
        pytest.param([(SHOP, "test_a", 3.0)], "Nothing else that is tied to a file reaches both limits.",
                     id="a-slow-file"),
    ],
)
def test_the_list_of_files_does_not_claim_to_know_untied_cases(tied, ending):
    text = render_slow_tests(review([*tied, ("elsewhere.test_x", "test_b", 9.0)]))
    tests, files = text.split("## Slowest files")
    files = files.split("## Repeated setup")[0]
    assert files.rstrip().endswith(ending)
    assert "none stands out" not in files
    assert "stop here" not in files
    assert "Nothing else reaches both limits: stop here." in tests


def test_working_directory_ties_cases_to_files(checkout, example, slow, monkeypatch):
    report, log = example
    elsewhere = checkout / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    printed = slow(report, "--pytest-output", log, "--working-directory", checkout, "--json")
    assert json.loads(printed) == EXAMPLE_JSON


def test_a_bun_report_is_read():
    reviewed = review([("cart > total", "adds [tax]", 3.0), ("", "adds", 1.0)], file=BUN_FILE)
    assert rows(reviewed.tests) == [
        (f"{BUN_FILE}::cart > total::adds [tax]", 1, 3.0, 3.0, 0.75),
        (f"{BUN_FILE}::adds", 1, 1.0, 1.0, 0.25),
    ]
    assert rows(reviewed.files) == [(BUN_FILE, 2, 4.0, 3.0, 1.0)]


@pytest.mark.parametrize("time", [None, "nan", "-1", "slow"])
def test_an_unusable_time_is_not_zero(time):
    reviewed = review([(SHOP, "test_a", 2.0), (SHOP, "test_b", time)])
    assert (reviewed.cases, reviewed.seconds, reviewed.untimed_results) == (1, 2.0, 1)
    text = render_slow_tests(reviewed)
    assert "gives no usable time: 1." in text
    assert "Left out: failed" not in text


PASSING = '<testsuite><testcase classname="x" name="test_a" time="2"/></testsuite>'
INVALID_REPORT = "missing or invalid JUnit report: report.xml"
NO_TIME = "no passing test with a time above zero"
TOO_LARGE = "the times in these reports are too large to add up"
HUGE = PASSING.replace('time="2"', 'time="1e308"')


@pytest.mark.parametrize(
    ("report", "arguments", "message"),
    [
        pytest.param(None, [], INVALID_REPORT, id="no-report"),
        pytest.param("<testsuite>", [], INVALID_REPORT, id="cut-off"),
        pytest.param(f'<!DOCTYPE testsuite [<!ENTITY name "x">]>{PASSING.replace("test_a", "&name;")}', [],
                     INVALID_REPORT, id="entity"),
        pytest.param("<html/>", [], INVALID_REPORT, id="other-root"),
        pytest.param(PASSING, ["tests/../report.xml"], "name each JUnit report once", id="same-report-twice"),
        pytest.param(PASSING.replace("/><", "><failure/></testcase><"), [], NO_TIME, id="only-a-failure"),
        pytest.param(PASSING.replace('time="2"', 'time="0.0"'), [], NO_TIME, id="only-zero"),
        pytest.param(f"<testsuites>{HUGE}{HUGE}</testsuites>", [], TOO_LARGE, id="endless-time"),
        pytest.param(f"<testsuites>{PASSING}{HUGE}{HUGE}</testsuites>".replace('1e308"/>', '1e308"><error/></testcase>'),
                     [], TOO_LARGE, id="endless-failed-time"),
        pytest.param(PASSING, ["--pytest-output", "no-list.log"],
                     "no list of slowest durations in no-list.log: run pytest with --durations=0", id="no-list"),
        pytest.param(PASSING, ["--limit", "0"], "--limit must be at least 1", id="limit"),
        pytest.param(PASSING, ["--pytest-output", "missing.log"], "missing.log", id="no-output-file"),
    ],
)
def test_unusable_input_stops_with_a_reason(report, arguments, message, capsys):
    if report is not None:
        Path("report.xml").write_text(report, encoding="utf-8")
    pytest_output(Path("no-list.log"), "3 passed in 0.12s")

    with pytest.raises(SystemExit) as stopped:
        main(["slow", "report.xml", *arguments])

    printed = capsys.readouterr()
    assert (stopped.value.code, printed.out) == (2, "")
    # argparse prints the usage first; the last line is the reason.
    assert message in printed.err.splitlines()[-1]


def test_one_long_setup_is_no_repeat():
    reviewed = review_setup(HEADER, "30.00s setup    tests/test_shop.py::test_a", RULE)
    whole_run = reviewed.setup.whole_run
    assert (whole_run.tests, whole_run.seconds, whole_run.repeated_seconds) == (1, 30.0, 0.0)
    assert (reviewed.setup.rows, reviewed.setup.files) == ([], 1)
    text = render_slow_tests(reviewed)
    assert "of 0.1 seconds or more: 1, in 1 file. These take 30.00s." in text
    assert "No file could save that much." in text


def test_files_are_listed_by_what_they_could_save():
    # Orders takes the longest and "fast" comes first by name. "Fast" needs its 0.10 to reach the limit of 1 second.
    output = [
        HEADER,
        "9.00s setup    tests/test_orders.py::test_a",
        "3.00s setup    tests/test_shop.py::test_a",
        "3.00s setup    tests/test_shop.py::test_b",
        "2.00s setup    tests/test_orders.py::test_b",
        "1.00s setup    tests/test_fast.py::test_a",
        "0.90s setup    tests/test_fast.py::test_b",
        "0.10s setup    tests/test_fast.py::test_c",
        RULE,
    ]
    assert [row.name for row in review_setup(*output).setup.rows] == [
        "tests/test_shop.py", "tests/test_orders.py", "tests/test_fast.py",
    ]

    reviewed = review_setup(*output, limit=1)

    assert reviewed.setup.model_dump() == {
        "complete": True, "files": 3, "qualifying": 3,
        "whole_run": {"name": "whole run", "tests": 7, "seconds": 19.0, "repeated_seconds": 6.0},
        "rows": [{"name": "tests/test_shop.py", "tests": 2, "seconds": 6.0, "repeated_seconds": 3.0}],
    }
    assert "\n\nMore that reach the limit: 2. `--limit 3` shows them.\n\n" in render_slow_tests(reviewed)


H, H2 = "==== slowest durations ====", "== slowest 2 durations =="
A, B = "0.50s setup    a.py::x", "0.09s setup    a.py::y"


@pytest.mark.parametrize(
    ("output", "complete", "seconds"),
    [
        pytest.param([H, A, "(3 durations < 0.05s hidden.)"], True, 0.5, id="only-cheap-times-hidden"),
        pytest.param([H, A, "(3 durations < 0.1s hidden.)"], True, 0.5, id="hidden-below-our-limit"),
        pytest.param([H, A, "(3 durations < 0.5s hidden.)"], False, 0.5, id="costly-times-hidden"),
        pytest.param([H2, A, A], False, 1.0, id="cut-while-costly"),
        pytest.param([H2, A, B], True, 0.5, id="cut-below-our-limit"),
        pytest.param([H2, A, "=== done ==="], True, 0.5, id="fewer-than-asked-for"),
        pytest.param([H, A, "noise", A, "====="], False, 1.0, id="another-line-broke-in"),
        pytest.param([H, A], False, 0.5, id="cut-off"),
        pytest.param([H, A, "3 passed in 0.12s", "9.00s setup    a.py::x"], True, 0.5, id="quiet-summary"),
        pytest.param(["== slowest test durations ==", A, "",
                      "(0.00 durations hidden.  Use -vv to show these durations.)"], True, 0.5, id="before-pytest-6"),
    ],
)
def test_completeness_of_the_list(output, complete, seconds):
    setup = review_setup(*output).setup
    assert (setup.complete, setup.whole_run.seconds) == (complete, seconds)


def test_only_the_last_list_counts():
    setup = review_setup(
        HEADER, "9.00s setup    tests/test_shop.py::test_a", RULE,
        HEADER, "0.50s setup    tests/test_shop.py::test_b", RULE,
    ).setup
    assert (setup.whole_run.tests, setup.whole_run.seconds) == (1, 0.5)
    assert setup.complete is False


def test_an_incomplete_list_is_called_the_least(example, slow):
    report, log = example
    log.write_text(EXAMPLE_OUTPUT.replace("< 0.05s hidden", "< 0.5s hidden"), encoding="utf-8")
    warning = "so the real numbers can be higher"
    assert warning in slow(report, "--pytest-output", log)
    assert warning not in EXAMPLE_MARKDOWN


@pytest.mark.parametrize(
    ("first_end", "second_end", "complete"),
    [
        pytest.param([RULE], [RULE], True, id="both-complete"),
        pytest.param([], [RULE], False, id="first-cut-off"),
        pytest.param([RULE], [], False, id="second-cut-off"),
    ],
)
def test_outputs_of_several_runs_are_joined(first_end, second_end, complete, example, slow):
    report, _ = example
    first = pytest_output(Path("first.log"), HEADER, "4.00s setup    tests/test_shop.py::test_b",
                          "2.00s setup    tests/test_shop.py::test_a", *first_end)
    second = pytest_output(Path("second.log"), HEADER, "4.00s setup    tests/test_shop.py::test_a", *second_end)
    setup = json.loads(slow(report, "--pytest-output", first, "--pytest-output", second, "--json"))["setup"]
    assert setup["rows"] == [{"name": "tests/test_shop.py", "tests": 2, "seconds": 7.0, "repeated_seconds": 3.0}]
    assert setup["complete"] is complete


@pytest.mark.parametrize(
    ("end", "warned"),
    [pytest.param([RULE], False, id="complete"), pytest.param([], True, id="cut-off")],
)
def test_no_costly_setup_is_said(end, warned):
    reviewed = review_setup(HEADER, "0.09s setup    tests/test_shop.py::test_a", *end)
    text = render_slow_tests(reviewed)
    assert reviewed.setup.whole_run.tests == 0
    assert "No setup or teardown of 0.1 seconds or more is listed." in text
    assert ("so the real numbers can be higher" in text) is warned


def test_names_cannot_break_the_table():
    text = render_slow_tests(review([(None, "a | b `c`\n<b>", 2.0)], file=BUN_FILE))
    name = rf"``{BUN_FILE}::a \| b `c` <b>``"
    assert f"| {name} | 1 | 2.00s | 2.00s | 100.0% |" in text.splitlines()


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        pytest.param("x" * 300, "x" * 175 + "...", id="long"),
        pytest.param("a\u202eb", "a b", id="direction-override"),
    ],
)
def test_names_are_bounded_and_printable(name, shown):
    assert only_name(review([(None, name, 2.0)], file=BUN_FILE)) == f"{BUN_FILE}::{shown}"


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (0, "0.00s"),
        (0.3, "0.30s"),
        (59.99, "59.99s"),
        (59.999, "1m 0s"),
        (161.591, "2m 42s"),
        (3725, "1h 2m 5s"),
        (None, "unavailable"),
    ],
)
def test_precise_durations(seconds, expected):
    assert format_duration(seconds, style="precise") == expected


REAL_TEST = """\
import time

import pytest


@pytest.fixture
def shop():
    time.sleep(0.11)


@pytest.mark.parametrize("currency", ["EUR", "USD"])
def test_waits(shop, currency):
    time.sleep(0.6)
"""


def test_real_pytest_output_is_understood(checkout):
    (checkout / "test_real.py").write_text(REAL_TEST, encoding="utf-8")
    # The outer run's own options and CI settings must not reach this one.
    inherited = {key: value for key, value in os.environ.items() if key not in {"GITHUB_ACTIONS", "PYTEST_ADDOPTS"}}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--junitxml=junit.xml",
         "--durations=0", "--durations-min=0.1"],
        cwd=checkout, env={**inherited, "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"},
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr

    reviewed = review_slow_tests([Path("junit.xml")], [pytest_output(Path("pytest.log"), result.stdout)])

    [row] = reviewed.tests.rows
    assert (row.name, row.cases) == ("test_real.py::test_waits", 2)
    assert row.seconds >= 1.4
    assert reviewed.setup.complete is True
    assert reviewed.setup.whole_run.tests == 2
    assert reviewed.setup.whole_run.repeated_seconds >= 0.11


def test_review_slow_tests_attributes_bun_case_to_ts_file_even_when_python_module_collides(checkout):
    (checkout / "src").mkdir()
    (checkout / "src/a.test.ts").write_text("", encoding="utf-8")
    (checkout / "Cart.py").write_text("", encoding="utf-8")
    (checkout / "tests").mkdir(exist_ok=True)
    (checkout / "tests/test_inherited.py").write_text("", encoding="utf-8")

    bun_report = checkout / "bun.xml"
    bun_report.write_text(
        '<testsuites><testsuite name="src/a.test.ts" tests="1" failures="0">'
        '<testcase name="adds" classname="Cart" file="src/a.test.ts" time="2.0" />'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    reviewed_bun = review_slow_tests([bun_report], [])
    assert [row.name for row in reviewed_bun.files.rows] == ["src/a.test.ts"]

    # Control: pytest inherited-class case whose `file` points to site-packages `.py`
    # still resolves to the in-workspace module named by `classname`.
    py_report = checkout / "py.xml"
    py_report.write_text(
        '<testsuites><testsuite name="pytest" tests="1" failures="0">'
        '<testcase name="test_it" classname="tests.test_inherited.SubTest" '
        'file="/usr/lib/python3.14/site-packages/lib/base.py" time="2.0" />'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    reviewed_py = review_slow_tests([py_report], [])
    assert [row.name for row in reviewed_py.files.rows] == ["tests/test_inherited.py"]
