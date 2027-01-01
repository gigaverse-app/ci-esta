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


TRACKED = [
    "tests/test_a.py", "tests/base.py", "tests/v1.py", "tests/v1.2/test_d.py", "tests/v1.beta/test_e.py", "my-tests/test_h.py",
    "pkg/tests/test_a.py", "pkg/tests/test_b.py", "other/tests/test_b.py", "src/login.py", "src/i.test.ts", "web/cart.test.ts",
    "app/services.py", "cart/test_c.py", "src/cart.py", "src/a.b.test.ts", "tests/test_cart.py", "pytest.py",
]
NOT_LOADED = '<error message="collection failure"/>'


def _failed_files(report: Path, tracked: list[str]) -> dict[str, int]:
    return dict(junit.junit_counts(report, files=junit.TestFiles(tracked)).failed_files or {})


@pytest.mark.parametrize("case, expected", [
    pytest.param('classname="my-tests.test_h"', "my-tests/test_h.py", id="module"),
    pytest.param('classname="pkg.tests.test_a.TestX.TestIn"', "pkg/tests/test_a.py", id="classes"),
    pytest.param(f'classname="" name="pkg.tests.test_b">{NOT_LOADED}', "pkg/tests/test_b.py", id="file-not-loaded"),
    pytest.param(f'classname="" name="services.cart">{NOT_LOADED}', None, id="folder-not-loaded-beside-a-file"),
    pytest.param('classname="app.services.cart"', None, id="lower-case-is-no-class"),
    pytest.param(f'classname="" name="cart">{NOT_LOADED}', None, id="not-loaded-could-be-a-folder"),
    pytest.param('classname="" name="test_cart"><failure message="assert 1 == 2"/>', None, id="loaded-from-outside-the-root"),
    pytest.param('classname="pytest" name="internal"><error message="internal error"/>', None, id="error-of-pytest-itself"),
    pytest.param('classname="cart.TestX"', "src/cart.py", id="loaded-is-no-folder"),
    pytest.param('classname="src/i.test.ts"', "src/i.test.ts", id="path-as-classname"),
    pytest.param('classname="login" file="src/i.test.ts"', "src/i.test.ts", id="bun-file-before-classname"),
    pytest.param(r'classname="x" file=".\src\i.test.ts"', "src/i.test.ts", id="bun-on-windows"),
    pytest.param('classname="deep x &gt; login" name="each 1" file="cart.test.ts"', "web/cart.test.ts", id="bun-in-a-folder"),
    pytest.param('classname="x" file="src/a/b.test.ts"', None, id="bun-folder-is-no-dot"),
    pytest.param('classname="tests.test_a"', None, id="two-fit-top-and-below"),
    pytest.param('classname="tests.test_b"', None, id="two-fit-below"),
    pytest.param('classname="tests.v1.2.test_d"', "tests/v1.2/test_d.py", id="folder-with-a-dot"),
    pytest.param('classname="tests.v1.2.test_gone"', None, id="number-is-no-class"),
    pytest.param('classname="tests.v1.beta.test_gone"', None, id="folder-could-be-a-class"),
    pytest.param('classname="login &gt; x"', None, id="not-a-module"),
    pytest.param('name="login"', None, id="no-classname"),
    pytest.param('classname="tests.test_nope.TestX" file="tests/base.py"', None, id="python-file-is-not-used"),
    pytest.param('classname="login" file="/x/src/i.test.ts"', None, id="absolute-file"),
    pytest.param("", None, id="no-attributes"),
])
def test_a_failed_test_has_a_file_only_when_exactly_one_fits(tmp_path: Path, case: str, expected: str | None) -> None:
    attributes, _, inside = case.partition(">")
    report = _write_junit(tmp_path, "report.xml",
                          f"<testcase {attributes}>{inside or FAILED}</testcase><testcase {attributes}/>")
    assert _failed_files(report, TRACKED) == ({expected: 1} if expected else {})
    assert junit.junit_counts(report).failed == 1


def test_files_of_failed_tests_are_bounded_and_the_ones_with_most_failures_stay(tmp_path: Path) -> None:
    tracked = [f"tests/test_{number}.py" for number in range(1005)]
    cases = [path[:-3].replace("/", ".") for path in [*tracked, tracked[-1]]]
    report = _write_junit(tmp_path, "report.xml", "".join(_case("t", FAILED, f'classname="{case}"') for case in cases))
    found = _failed_files(report, tracked)
    assert len(found) == 1000 and next(iter(found.items())) == (tracked[-1], 2)


@pytest.mark.parametrize("family", ["xunit1", "xunit2"])
def test_real_pytest_failures_are_placed_where_pytest_collected_them(tmp_path: Path, family: str) -> None:
    files = {
        "sub/pytest.ini": f"[pytest]\njunit_family = {family}\naddopts = --doctest-glob=*.md --doctest-glob=*.txt\n",
        "sub/docs/guide.md": ">>> 1\n2\n", "sub/docs/guide.py": "", "sub/tests/test_real.txt": ">>> 1\n2\n",
        "sub/tests/base.py": "class Shared:\n    def test_inherited(self): assert False\n",
        "sub/tests/test_broken.py": "import no_such_module_anywhere\n",
        "sub/tests/cart/conftest.py": "import no_such_module_anywhere\n", "sub/tests/cart.py": "",
        "sub/tests/test_real.py": """
import pytest
from base import Shared
class TestIt(Shared): pass
@pytest.mark.parametrize("value", ["a/b.py::c"])
def test_each(value): assert False
@pytest.fixture
def broken(): raise OSError
def test_error(broken): pass
""",
    }
    _touch_test_files(tmp_path, *files)
    for path, text in files.items():
        (tmp_path / path).write_text(text)
    ran = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--junitxml=report.xml",
                          "--continue-on-collection-errors", "sub"], cwd=tmp_path, capture_output=True, text=True)
    assert "4 failed, 3 errors" in ran.stdout
    # For a doctest in a text file, `xunit2` writes only `docs.guide.md`, which is no class `md` in `docs/guide.py`.
    texts = {"sub/docs/guide.md": 1, "sub/tests/test_real.txt": 1} if family == "xunit1" else {}
    assert _failed_files(tmp_path / "report.xml", [*files]) == {
        "sub/tests/test_real.py": 3, "sub/tests/test_broken.py": 1, **texts,
    }
