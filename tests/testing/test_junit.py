import subprocess
import sys
from pathlib import Path

import pytest

from ci_esta.testing import junit
from ci_esta.testing.junit import (
    DEFAULT_CANARY_MAX_FILES,
    format_duration,
    plan_failure_canary,
    summarize_junit_timings,
)
from ci_esta.testing.report_dialects import DIALECTS, ReportDialect, get_dialect


def _write_junit(tmp_path: Path, name: str, testcases: str) -> Path:
    report = tmp_path / name
    report.write_text(f'<testsuite name="pytest">{testcases}</testsuite>')
    return report


def _touch_test_files(root: Path, *paths: str) -> None:
    for value in paths:
        path = root / value
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()


def test_summarizes_total_and_slowest_shard_time(tmp_path: Path) -> None:
    first = tmp_path / "first.xml"
    first.write_text('<testsuites><testsuite name="a" time="40.25"/><testsuite name="b" time="10.25"/></testsuites>')
    second = tmp_path / "second.xml"
    second.write_text('<testsuite name="pytest" time="70.0"/>')

    timings = summarize_junit_timings([first, second])

    assert timings.total_seconds == pytest.approx(120.5)
    assert timings.wall_seconds == pytest.approx(70.0)


def test_ignores_malformed_and_entity_bearing_xml(tmp_path: Path) -> None:
    malformed = tmp_path / "malformed.xml"
    malformed.write_text("<testsuites>")
    unsafe = tmp_path / "unsafe.xml"
    unsafe.write_text('<!DOCTYPE testsuite [<!ENTITY duration "12.4">]><testsuite time="&duration;"/>')

    timings = summarize_junit_timings([malformed, unsafe])

    assert timings.total_seconds == 0.0
    assert timings.wall_seconds == 0.0


def test_ignores_suites_without_a_numeric_duration(tmp_path: Path) -> None:
    report = tmp_path / "invalid-durations.xml"
    report.write_text('<testsuites><testsuite name="missing"/><testsuite name="invalid" time="slow"/></testsuites>')

    timings = summarize_junit_timings([report])

    assert timings.total_seconds == 0.0
    assert timings.wall_seconds == 0.0


def test_failure_canary_selects_whole_files_with_terminal_failures(tmp_path: Path) -> None:
    _touch_test_files(tmp_path, "tests/test_first.py", "tests/test_second.py")
    report = _write_junit(
        tmp_path,
        "report.xml",
        """
        <testcase file="tests/test_first.py" name="test_passes" />
        <testcase file="tests/test_first.py" name="test_fails"><failure /></testcase>
        <testcase file="tests/test_first.py" name="test_was_not_the_failure" />
        <testcase file="tests/test_second.py" name="test_errors"><error /></testcase>
        <testcase file="tests/test_skipped.py" name="test_skipped"><skipped /></testcase>
        """,
    )

    plan = plan_failure_canary([report], working_directory=tmp_path)

    assert plan.selected_files == ["tests/test_first.py", "tests/test_second.py"]
    assert plan.failing_file_count == 2
    assert plan.terminal_failure_count == 2
    assert plan.truncated is False


def test_failure_canary_treats_flaky_failure_as_pass_and_rerun_failure_as_terminal(tmp_path: Path) -> None:
    _touch_test_files(tmp_path, "tests/test_flaky_pass.py", "tests/test_flaky_fail.py", "tests/test_rerun_fail.py")
    # Real cargo-nextest 0.9.155 JUnit shapes:
    # - flaky-result="pass": <flakyFailure>/<flakyError> WITHOUT <failure>/<error>, suite failures="0"
    # - flaky-result="fail": <failure type="flaky failure"/> + <flakyFailure>, suite failures="1"
    # - terminal retry failure: <failure> + <rerunFailure>, suite failures="1"
    flaky_pass_report = _write_junit(
        tmp_path,
        "nextest-flaky-pass.xml",
        """
        <testcase file="tests/test_flaky_pass.py" name="test_flaky_pass" time="0.1">
          <flakyFailure message="attempt 1 failed" />
        </testcase>
        <testcase file="tests/test_flaky_pass.py" name="test_flaky_error" time="0.2">
          <flakyError message="attempt 1 errored" />
        </testcase>
        """,
    )
    assert plan_failure_canary([flaky_pass_report], working_directory=tmp_path).selected_files == []
    learned = junit.learn_junit_timings([flaky_pass_report], working_directory=tmp_path)
    assert learned.durations["tests/test_flaky_pass.py"] == pytest.approx(0.3)

    failing_report = _write_junit(
        tmp_path,
        "nextest-flaky-fail.xml",
        """
        <testcase file="tests/test_flaky_pass.py" name="test_flaky_pass" time="0.1">
          <flakyFailure message="attempt 1 failed" />
        </testcase>
        <testcase file="tests/test_flaky_fail.py" name="test_configured_flaky_fail" time="0.1">
          <failure message="passed on retry but configured to fail when flaky" type="flaky failure" />
          <flakyFailure message="attempt 1 failed" />
        </testcase>
        <testcase file="tests/test_rerun_fail.py" name="test_still_fails" time="0.2">
          <failure message="attempt 2 failed" />
          <rerunFailure message="attempt 1 failed" />
        </testcase>
        """,
    )

    plan = plan_failure_canary([failing_report], working_directory=tmp_path)
    assert plan.selected_files == ["tests/test_flaky_fail.py", "tests/test_rerun_fail.py"]
    assert plan.failing_file_count == 2
    assert plan.terminal_failure_count == 2
    counts = junit.junit_counts(failing_report)
    assert counts is not None and counts.failed == 2 and counts.passed == 1
    with pytest.raises(ValueError, match="unsuccessful JUnit report"):
        junit.learn_junit_timings([failing_report], working_directory=tmp_path)


def test_failure_canary_deduplicates_and_ranks_files_by_failure_count(tmp_path: Path) -> None:
    _touch_test_files(tmp_path, "tests/test_one.py", "tests/test_two.py", "tests/test_three.py")
    first = _write_junit(
        tmp_path,
        "first.xml",
        """
        <testcase file="tests/test_one.py" name="test_a"><failure /></testcase>
        <testcase file="tests/test_two.py" name="test_b"><failure /></testcase>
        """,
    )
    second = _write_junit(
        tmp_path,
        "second.xml",
        """
        <testcase file="tests/test_two.py" name="test_c"><error /></testcase>
        <testcase file="./tests/test_three.py" name="test_d"><failure /></testcase>
        """,
    )

    plan = plan_failure_canary([first, second], max_files=2, working_directory=tmp_path)

    assert plan.selected_files == ["tests/test_two.py", "tests/test_one.py"]
    assert plan.failing_file_count == 3
    assert plan.terminal_failure_count == 4
    assert plan.truncated is True


def test_failure_canary_uses_bounded_default_and_ignores_unusable_paths(tmp_path: Path) -> None:
    _touch_test_files(
        tmp_path,
        *(f"tests/test_{index}.py" for index in range(DEFAULT_CANARY_MAX_FILES + 2)),
    )
    cases = "".join(
        f'<testcase file="tests/test_{index}.py" name="test_failure"><failure /></testcase>'
        for index in range(DEFAULT_CANARY_MAX_FILES + 2)
    )
    cases += '<testcase name="test_without_file"><failure /></testcase>'
    cases += '<testcase file="../outside.py" name="test_unsafe"><failure /></testcase>'
    cases += '<testcase file="/tmp/test_absolute.py" name="test_absolute"><failure /></testcase>'
    cases += '<testcase file="C:\\tmp\\test_windows.py" name="test_windows"><failure /></testcase>'
    report = _write_junit(tmp_path, "report.xml", cases)

    plan = plan_failure_canary([report], working_directory=tmp_path)

    assert len(plan.selected_files) == DEFAULT_CANARY_MAX_FILES
    assert plan.failing_file_count == DEFAULT_CANARY_MAX_FILES + 2
    assert plan.truncated is True


def test_failure_canary_ignores_invalid_reports_and_rejects_invalid_limit(tmp_path: Path) -> None:
    malformed = tmp_path / "malformed.xml"
    malformed.write_text("<testsuite>")
    unsafe = tmp_path / "unsafe.xml"
    unsafe.write_text('<!DOCTYPE testsuite [<!ENTITY path "tests/test_bad.py">]><testcase file="&path;"/>')

    assert plan_failure_canary([malformed, unsafe]).selected_files == []
    with pytest.raises(ValueError, match="max_files must be at least 1"):
        plan_failure_canary([], max_files=0)


def test_failure_canary_drops_files_missing_from_the_current_checkout(tmp_path: Path) -> None:
    report = _write_junit(
        tmp_path,
        "report.xml",
        '<testcase file="tests/test_deleted.py" name="test_failure"><failure /></testcase>',
    )

    plan = plan_failure_canary([report], working_directory=tmp_path)

    assert plan.selected_files == []
    assert plan.failing_file_count == 1
    assert plan.stale_file_count == 1


@pytest.mark.parametrize(
    ("classname", "expected_file"),
    (
        (
            "deployment.scripts.tests.test_ci_observability",
            "deployment/scripts/tests/test_ci_observability.py",
        ),
        (
            "deployment.scripts.tests.test_ci_observability.TestReporter",
            "deployment/scripts/tests/test_ci_observability.py",
        ),
        ("deployment.scripts.tests.test_missing.TestReporter", None),
        ("deployment.scripts.tests.test_ci_observability.Test-Reporter", None),
    ),
    ids=("module", "class-suffix", "missing-module", "invalid-identifier"),
)
def test_failure_canary_resolves_only_current_xunit2_modules(
    tmp_path: Path,
    classname: str,
    expected_file: str | None,
) -> None:
    """
    INVARIANT: xUnit2 evidence selects only a current in-workspace module.
    """
    _touch_test_files(tmp_path, "deployment/scripts/tests/test_ci_observability.py")
    report = _write_junit(
        tmp_path,
        "report.xml",
        f'<testcase classname="{classname}" name="test_failure"><failure /></testcase>',
    )

    plan = plan_failure_canary([report], working_directory=tmp_path)

    assert plan.selected_files == ([expected_file] if expected_file is not None else [])
    assert plan.invalid_path_count == (0 if expected_file is not None else 1)


def test_failure_canary_drops_symlinks_that_escape_the_current_checkout(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    tests_dir = workspace / "tests"
    tests_dir.mkdir(parents=True)
    outside = tmp_path / "test_outside.py"
    outside.touch()
    (tests_dir / "test_link.py").symlink_to(outside)
    report = _write_junit(
        tmp_path,
        "report.xml",
        '<testcase file="tests/test_link.py" name="test_failure"><failure /></testcase>',
    )

    plan = plan_failure_canary([report], working_directory=workspace)

    assert plan.selected_files == []
    assert plan.stale_file_count == 1


def test_failure_canary_treats_symlink_loops_as_stale_evidence(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    tests_dir = workspace / "tests"
    tests_dir.mkdir(parents=True)
    loop = tests_dir / "test_loop.py"
    loop.symlink_to(loop)
    report = _write_junit(
        tmp_path,
        "report.xml",
        '<testcase file="tests/test_loop.py" name="test_failure"><failure /></testcase>',
    )

    plan = plan_failure_canary([report], working_directory=workspace)

    assert plan.selected_files == []
    assert plan.stale_file_count == 1


@pytest.mark.parametrize(
    ("unsafe_path_xml", "unsafe_path"),
    [
        ("--collect-only.py", "--collect-only.py"),
        ("tests/test_ok.py&#10;--collect-only.py", "tests/test_ok.py\n--collect-only.py"),
        ("tests/test_ok.py&#13;--co.py", "tests/test_ok.py\r--co.py"),
    ],
)
def test_failure_canary_rejects_paths_that_can_change_pytest_arguments(
    tmp_path: Path,
    unsafe_path_xml: str,
    unsafe_path: str,
) -> None:
    _touch_test_files(tmp_path, unsafe_path)
    report = _write_junit(
        tmp_path,
        "report.xml",
        f'<testcase file="{unsafe_path_xml}" name="test_failure"><failure /></testcase>',
    )

    plan = plan_failure_canary([report], working_directory=tmp_path)

    assert plan.selected_files == []
    assert plan.invalid_path_count == 1


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [(9.4, "9s"), (59.6, "59s"), (568.9, "9m 28s"), (3723.9, "1h 2m 3s")],
)
def test_formats_human_readable_duration(seconds: float, expected: str) -> None:
    assert format_duration(seconds) == expected


FAILED, ERROR, SKIPPED = "<failure/>", "<error/>", "<skipped/>"


def _case(name: str, inside: str = "", classname: str = 'classname="t"') -> str:
    return f'<testcase {classname} name="{name}">{inside}</testcase>'


@pytest.mark.parametrize("xml, counts, names", [
    pytest.param(f"<testsuite>{_case('a')}{_case('b', FAILED)}{_case('c', ERROR)}{_case('d', SKIPPED)}</testsuite>",
                 (4, 1, 2, 1), ["t::b", "t::c"], id="each-kind"),
    pytest.param(f"<testsuites><testsuite>{_case('a')}<testsuite>{_case('b', FAILED)}</testsuite></testsuite></testsuites>",
                 (2, 1, 1, 0), ["t::b"], id="nested-suites"),
    pytest.param(f'<testsuite xmlns="urn:x">{_case("a", SKIPPED)}{_case("b", FAILED)}</testsuite>',
                 (2, 0, 1, 1), ["t::b"], id="namespace"),
    pytest.param(f"<testsuite>{_case('a', SKIPPED + FAILED + ERROR)}</testsuite>", (1, 0, 1, 0), ["t::a"], id="one-case-once"),
    pytest.param(f"<testsuite>{_case('a', FAILED, '')}</testsuite>", (1, 0, 1, 0), ["a"], id="no-classname"),
    pytest.param("<testsuite tests='9' failures='9'/>", (0, 0, 0, 0), [], id="empty-suite"),
    pytest.param("<testsuites/>", (0, 0, 0, 0), [], id="no-suites"),
])
def test_counts_each_test_case_once(tmp_path: Path, xml: str, counts: tuple[int, ...], names: list[str]) -> None:
    (tmp_path / "report.xml").write_text(xml)
    found = junit.junit_counts(tmp_path / "report.xml")
    assert (found.total, found.passed, found.failed, found.skipped) == counts
    assert found.failed_names == names


@pytest.mark.parametrize("xml", [
    None, "", "<testsuite><testcase", "<coverage><testcase/></coverage>",
    '<!DOCTYPE testsuite [<!ENTITY a "aa"><!ENTITY b "&a;&a;">]><testsuite><testcase name="&b;"/></testsuite>',
], ids=["missing", "empty", "cut-off", "other-root", "entities"])
def test_counts_are_unknown_without_a_readable_junit_file(tmp_path: Path, xml: str | None) -> None:
    if xml is not None:
        (tmp_path / "report.xml").write_text(xml)
    assert junit.junit_counts(tmp_path / "report.xml") is None


def test_counts_agree_with_a_real_pytest_run(tmp_path: Path) -> None:
    (tmp_path / "test_real.py").write_text("""
import pytest
def test_passes(): pass
def test_fails(): assert False
@pytest.mark.skip
def test_skipped(): pass
@pytest.mark.xfail
def test_expected(): assert False
@pytest.fixture
def broken(): raise OSError
def test_error(broken): pass
""")
    ran = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--junitxml=report.xml", "test_real.py"],
        cwd=tmp_path, capture_output=True, text=True,
    )
    assert "1 failed, 1 passed, 1 skipped, 1 xfailed, 1 error" in ran.stdout
    found = junit.junit_counts(tmp_path / "report.xml")
    assert (found.total, found.passed, found.failed, found.skipped) == (5, 1, 2, 2)
    assert sorted(found.failed_names) == ["test_real::test_error", "test_real::test_fails"]


def test_plan_failure_canary_supports_report_dialect_and_validates_custom_resolver_paths(tmp_path: Path) -> None:
    _touch_test_files(tmp_path, "src/app.test.ts", "-flag.rs", "tests/valid.rs")
    abs_file = tmp_path / "tests/valid.rs"
    lf_file = tmp_path / "tests/line\nbreak.rs"
    lf_file.write_text("", encoding="utf-8")

    report = _write_junit(
        tmp_path,
        "bun.xml",
        '<testcase file="src/app.test.ts" classname="" name="fails"><failure /></testcase>',
    )
    plan = plan_failure_canary([report], working_directory=tmp_path, dialect=DIALECTS["bun"])
    assert plan.selected_files == ["src/app.test.ts"]

    # Raw custom resolver returning unvalidated XML attributes: junit must still reject
    # absolute paths, leading-dash options, and newline-bearing paths before serializing.
    raw_dialect = ReportDialect("raw", (".rs",), lambda case, _repo: case.get("file"))
    hostile = _write_junit(
        tmp_path,
        "raw.xml",
        (
            '<testcase file="tests/valid.rs" name="ok"><failure /></testcase>'
            f'<testcase file="{abs_file}" name="abs"><failure /></testcase>'
            '<testcase file="-flag.rs" name="opt"><failure /></testcase>'
            '<testcase file="tests/line&#10;break.rs" name="lf"><failure /></testcase>'
            '<testcase file="tests/missing.rs" name="stale"><failure /></testcase>'
        ),
    )
    raw_plan = plan_failure_canary([hostile], working_directory=tmp_path, dialect=raw_dialect)
    assert raw_plan.selected_files == ["tests/valid.rs"]
    assert raw_plan.invalid_path_count == 3
    assert raw_plan.stale_file_count == 1

    with pytest.raises(ValueError, match="unknown report dialect"):
        get_dialect("unknown")
