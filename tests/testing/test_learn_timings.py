"""Learn scheduling hints from real pytest reports without trusting broken evidence."""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ci_esta.testing.cli import main
from ci_esta.testing.junit import learn_junit_timings
from ci_esta.testing.report_dialects import DIALECTS, ReportDialect
from ci_esta.testing.timing_feedback import main as feedback


def test_real_pytest_report_drives_exact_file_shards(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    tests = tmp_path / "tests"
    tests.mkdir()
    for name in ("one", "two"):
        (tests / f"test_{name}.py").write_text("def test_passes():\n    assert 2 + 2 == 4\n")
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "--junitxml=timings.xml"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert main(["learn", "timings.xml", "--output", "durations.json"]) == 0
    durations = json.loads(Path("durations.json").read_text())
    assert set(durations) == {"tests/test_one.py", "tests/test_two.py"}
    assert all(value >= 0 for value in durations.values())
    assert (
        main(["plan", "--durations", "durations.json", "--shards", "2", "--exact-files", "--output-dir", "splits"]) == 0
    )
    planned = "\n".join(path.read_text() for path in Path("splits").glob("*.txt"))
    assert "tests/test_one.py" in planned
    assert "tests/test_two.py" in planned


def test_cases_inherited_from_a_library_teach_the_module_that_collected_them(tmp_path, monkeypatch):
    """
    INVARIANT: a case costs the test module pytest collected it from, not the file that defines it.

    Contract suites inherit their test methods from an installed package, so xunit1 reports name a
    site-packages file for them. Counting those cases as unmapped stopped a whole run from teaching.
    """
    monkeypatch.chdir(tmp_path)
    library = tmp_path / "site-packages" / "contracts"
    library.mkdir(parents=True)
    (library / "__init__.py").write_text("")
    (library / "base.py").write_text("class Contract:\n    def test_holds(self):\n        assert True\n")
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_contract.py").write_text(
        "from contracts.base import Contract\n\n\nclass TestMine(Contract):\n    pass\n"
    )
    (tests / "test_plain.py").write_text("def test_passes():\n    assert True\n")
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "tests", "-o", "junit_family=xunit1",
         "--junitxml=timings.xml", "-p", "no:cacheprovider"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PYTHONPATH": str(tmp_path / "site-packages")},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = Path("timings.xml").read_text().replace("\\", "/")
    assert 'file="site-packages/contracts/base.py"' in report, "pytest names the library file"

    learned = learn_junit_timings([Path("timings.xml")])

    assert set(learned.durations) == {"tests/test_contract.py", "tests/test_plain.py"}
    assert learned.unmapped_cases == 0


@pytest.mark.parametrize(
    "contents",
    [
        "broken",
        "<unexpected/>",
        '<testsuite><testcase time="nan"/></testsuite>',
        '<testsuite><testcase time="-1"/></testsuite>',
        '<testsuite><testcase time="1"><failure/></testcase></testsuite>',
        '<testsuite errors="1"/>',
    ],
)
def test_invalid_or_failed_report_preserves_previous_manifest(tmp_path, contents):
    report = tmp_path / "junit.xml"
    report.write_text(contents)
    output = tmp_path / "durations.json"
    output.write_text('{"tests/old.py": 42}')
    with pytest.raises(SystemExit):
        main(["learn", str(report), "--output", str(output)])
    assert output.read_text() == '{"tests/old.py": 42}'


def test_missing_report_preserves_previous_manifest(tmp_path):
    output = tmp_path / "durations.json"
    output.write_text("{}")
    with pytest.raises(SystemExit):
        main(["learn", str(tmp_path / "missing.xml"), "--output", str(output)])
    assert output.read_text() == "{}"


def test_unmapped_cases_are_reported_and_not_used_as_paths(tmp_path, capsys):
    test = tmp_path / "test_ok.py"
    test.write_text("")
    report = tmp_path / "junit.xml"
    report.write_text(
        '<testsuite><testcase file="test_ok.py" time="2"/>'
        '<testcase file="../outside.py" time="9"/>'
        '<testcase file="test_ok.py" time="0"><skipped/></testcase></testsuite>'
    )
    output = tmp_path / "durations.json"
    assert main(["learn", str(report), "--working-directory", str(tmp_path), "--output", str(output)]) == 0
    assert json.loads(output.read_text()) == {"test_ok.py": 2}
    assert "unmapped_cases=1" in capsys.readouterr().out


def test_action_glob_retains_source_reports_and_writes_summary(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    Path("test_ok.py").write_text("")
    Path("junit-1.xml").write_text('<testsuite><testcase file="test_ok.py" time="2"/></testsuite>')
    monkeypatch.setenv("INPUT_JUNIT_PATTERN", "junit-*.xml")
    monkeypatch.setenv("INPUT_TIMING_OUTPUT", "durations.json")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", "summary.md")
    feedback()
    assert json.loads(Path("durations.json").read_text()) == {"test_ok.py": 2}
    assert Path("junit-1.xml").exists()
    assert "Learned 1 test-file costs" in Path("summary.md").read_text()


def test_learn_junit_timings_learns_bun_reports_with_bun_dialect(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/a.test.ts").write_text("", encoding="utf-8")
    (tmp_path / "src/b.test.tsx").write_text("", encoding="utf-8")
    # Also place a Python module matching a Bun describe block name to prove BunDialect ignores classname.
    (tmp_path / "Cart.py").write_text("", encoding="utf-8")
    report = tmp_path / "bun-junit.xml"
    report.write_text(
        """<?xml version="1.0" encoding="UTF-8"?>
<testsuites name="bun test" tests="5" failures="0">
  <testsuite name="src/a.test.ts" file="src/a.test.ts" tests="3" failures="0">
    <testcase name="first" classname="Cart" time="0.4" file="src/a.test.ts" line="2" />
    <testcase name="second" classname="Cart" time="0.6" file="src/a.test.ts" line="5" />
    <testcase name="skip" classname="Cart" time="0.0" file="src/a.test.ts" line="9"><skipped /></testcase>
  </testsuite>
  <testsuite name="src/b.test.tsx" file="src/b.test.tsx" tests="2" failures="0">
    <testcase name="renders" classname="" time="1.25" file="src/b.test.tsx" line="2" />
    <testcase name="escapes" classname="" time="0.5" file="../outside.test.ts" line="3" />
  </testsuite>
</testsuites>
""",
        encoding="utf-8",
    )

    learned = learn_junit_timings([report], tmp_path, dialect=DIALECTS["bun"])

    assert learned.durations == {"src/a.test.ts": pytest.approx(1.0), "src/b.test.tsx": pytest.approx(1.25)}
    assert learned.skipped_cases == 1
    assert learned.unmapped_cases == 1


def test_learn_junit_timings_accepts_custom_report_dialect_and_enforces_path_safety(tmp_path):
    # Real cargo-nextest reports omit `file` and put binary_id in `classname`.
    binary_map = {"pkg::integration": "tests/integration.rs", "pkg::bad": "-option.rs"}
    nextest_like = ReportDialect("nextest-like", (".rs",), lambda case, _repo: binary_map.get(case.get("classname", "")))

    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/integration.rs").write_text("", encoding="utf-8")
    (tmp_path / "-option.rs").write_text("", encoding="utf-8")
    report = tmp_path / "nextest.xml"
    report.write_text(
        '<testsuites><testsuite name="pkg::integration" tests="2" failures="0">'
        '<testcase name="mod::works" classname="pkg::integration" time="2.5" />'
        '<testcase name="mod::bad" classname="pkg::bad" time="1.0" />'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )

    learned = learn_junit_timings([report], tmp_path, dialect=nextest_like)

    assert learned.durations == {"tests/integration.rs": pytest.approx(2.5)}
    assert learned.unmapped_cases == 1
