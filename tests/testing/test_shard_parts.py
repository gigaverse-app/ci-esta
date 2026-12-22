"""A divided test file, through real planning, shard pools, pytest, verification and timing learning."""

import json
import os
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree

import pytest

from ci_esta.testing.junit import FILE_PART_PROPERTY, learn_junit_timings
from ci_esta.testing.shard_parts import PartRecord, read_parts, verify_parts

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "examples/pytest-shards/run_shard.py"
VERIFIER = ROOT / "src/ci_esta/testing/evidence_scripts/verify.sh"
CLI = [sys.executable, "-m", "ci_esta.testing.cli"]
SLOW = "tests/test_slow.py"
SHARDS = 3


def write_cases(repo: Path, *cases: str) -> None:
    (repo / SLOW).write_text(
        f"import pytest\n@pytest.mark.parametrize('case', {list(cases)!r})\ndef test_case(case): pass\n"
    )


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    (tmp_path / "tests").mkdir()
    (tmp_path / "pytest.ini").write_text("[pytest]\nmarkers = external\n")
    (tmp_path / "tests/test_quick.py").write_text("def test_quick(): pass\n")
    write_cases(tmp_path, "a", "b", "c", "d", "e", "f", "g")
    (tmp_path / "impact.json").write_text(json.dumps({"test_roots": ["tests"], "split_files": {SLOW: SHARDS}}))
    (tmp_path / ".test_durations").write_text(json.dumps({SLOW: 90.0, "tests/test_quick.py": 1.0}))
    return tmp_path


def plan(repo: Path, *args: str) -> str:
    return subprocess.run(
        [*CLI, "plan", "--test-root", "tests", "--shards", str(SHARDS), "--exact-files", "--output-dir", "splits",
         "--split-config", "impact.json", *args],
        cwd=repo, check=True, capture_output=True, text=True,
    ).stdout


def run_pool(repo: Path, *args: str, runner: Path = RUNNER, pool: tuple[int, int] = (1, SHARDS)) -> int:
    return subprocess.run(
        [*CLI, "run-local", "--shards", str(SHARDS), "--first-shard", str(pool[0]), "--last-shard", str(pool[1]),
         "--log-dir", "logs", "--", sys.executable, str(runner), *args],
        cwd=repo,
    ).returncode


def verify(repo: Path, **bounds: int) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PLAN_SHARD_COUNT": str(SHARDS), "PLAN_MODE": "full", **{k: str(v) for k, v in bounds.items()}}
    return subprocess.run(["bash", str(VERIFIER)], cwd=repo, env=env, capture_output=True, text=True)


def executed(repo: Path) -> list[str]:
    return sorted(
        case.attrib["name"]
        for path in repo.glob("junit-group-*.xml")
        for case in ElementTree.parse(path).getroot().iter("testcase")
    )


def test_every_case_runs_once_and_the_file_is_learned_whole(repo: Path) -> None:
    # The planner never measured these cases; the sessions divide what they collect.
    write_cases(repo, "a", "renamed", "new", "d", "e", "f", "g")
    assert f"split={SLOW} parts={SHARDS}\n" in plan(repo)

    assert run_pool(repo) == 0

    assert executed(repo) == sorted([*(f"test_case[{case}]" for case in ("a", "renamed", "new", *"defg")), "test_quick"])
    result = verify(repo)
    assert result.returncode == 0, result.stdout + result.stderr
    learned = learn_junit_timings(sorted(repo.glob("junit-group-*.xml")), repo)
    assert set(learned.durations) == {SLOW, "tests/test_quick.py"} and not learned.incomplete_files


def test_each_pool_passes_and_the_gate_needs_every_part(repo: Path) -> None:
    plan(repo)
    assert run_pool(repo, pool=(1, 2)) == 0
    partial = verify(repo, PLAN_LAST_SHARD=2)
    assert partial.returncode == 0 and "Verify the whole plan" in partial.stdout, partial.stdout + partial.stderr

    assert verify(repo).returncode != 0
    assert run_pool(repo, pool=(3, 3)) == 0
    assert verify(repo).returncode == 0


def test_a_shard_that_ran_the_wrong_part_fails_the_gate(repo: Path) -> None:
    plan(repo)
    assert run_pool(repo) == 0
    receipts = {part.index: path for path in repo.glob("pytest-status-group-*") for part in read_parts(path)}
    receipts[2].write_text(receipts[1].read_text())

    result = verify(repo)

    assert result.returncode != 0 and "ran more than once" in result.stdout


def test_shards_that_collected_different_cases_fail_the_gate(repo: Path) -> None:
    plan(repo)
    assert run_pool(repo, pool=(1, 2)) == 0
    write_cases(repo, "a", "b", "c", "d", "e", "f", "another")
    assert run_pool(repo, pool=(3, 3)) == 0

    result = verify(repo)

    assert result.returncode != 0 and "collected different cases" in result.stdout


def test_a_command_that_ignores_its_part_is_refused(repo: Path) -> None:
    """Every shard would otherwise run the whole file and pass, for more time than before."""
    plan(repo)
    runner = repo / "old_runner.py"
    runner.write_text(RUNNER.read_text().replace("            *parts,\n", ""))

    assert run_pool(repo, runner=runner) != 0
    assert "group-N.args" in (repo / "logs/group-1.log").read_text()
    assert not list(repo.glob("pytest-status-group-*"))


def test_a_refused_shard_leaves_no_receipt_from_an_earlier_run(repo: Path) -> None:
    plan(repo)
    assert run_pool(repo) == 0
    ignoring = repo / "ignoring.py"
    ignoring.write_text(RUNNER.read_text().replace("*parts,", ""))

    assert run_pool(repo, runner=ignoring) == 1

    assert verify(repo).returncode != 0
    assert not list(repo.glob("pytest-status-group-*"))


def test_a_part_is_not_learned_as_the_file_when_the_root_directory_is_higher(repo: Path) -> None:
    subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "test_slow.py", "--selective-part=test_slow.py=1/2", "--junitxml=part.xml"],
        cwd=repo / "tests", check=True,
    )

    with pytest.raises(ValueError, match="cover only part of tests/test_slow.py"):
        learn_junit_timings([repo / "tests/part.xml"], repo)


def test_an_older_verifier_rejects_a_divided_file(repo: Path) -> None:
    plan(repo)
    assert run_pool(repo) == 0
    # The status case of the verifier released before parts, on the whole receipt.
    check = 'case "$(< pytest-status-group-1)" in 0|1) ;; *) exit 1 ;; esac'
    assert subprocess.run(["bash", "-c", check], cwd=repo).returncode == 1


def test_an_empty_part_is_complete_but_not_evidence_that_the_file_is_free(repo: Path) -> None:
    write_cases(repo, "only")
    plan(repo)
    assert run_pool(repo, "--record-deselected-files", "-m", "not external") == 0

    assert executed(repo) == ["test_case[only]", "test_quick"]
    assert verify(repo).returncode == 0
    assert not any("ci-esta.deselected-file" in path.read_text() for path in repo.glob("junit-group-*.xml"))


def test_a_file_the_filter_empties_still_reports_no_cost(repo: Path) -> None:
    (repo / SLOW).write_text("import pytest\n@pytest.mark.external\ndef test_case(): pass\n")
    plan(repo)
    run_pool(repo, "--record-deselected-files", "-m", "not external", "--completion-accept-all-deselected")

    assert verify(repo).returncode == 0
    assert learn_junit_timings(sorted(repo.glob("junit-group-*.xml")), repo).durations[SLOW] == 0.0


def report(repo: Path, name: str, seconds: float, *parts: str, file: str = "test_slow") -> Path:
    path = repo / name
    properties = "".join(f'<property name="{FILE_PART_PROPERTY}" value="{part}"/>' for part in parts)
    path.write_text(
        f'<testsuites><testsuite errors="0" failures="0"><properties>{properties}</properties>'
        f'<testcase classname="tests.{file}" name="x" time="{seconds}"/></testsuite></testsuites>'
    )
    return path


def test_a_part_is_never_learned_as_the_whole_file(repo: Path) -> None:
    first, second = report(repo, "1.xml", 3, f"{SLOW}=1/2"), report(repo, "2.xml", 4, f"{SLOW}=2/2")
    quick, whole = report(repo, "q.xml", 1, file="test_quick"), report(repo, "w.xml", 7)

    assert learn_junit_timings([first, second], repo).durations == {SLOW: 7.0}
    for reports in ([first, quick], [first, second, whole, quick]):
        learned = learn_junit_timings(reports, repo)
        assert learned.durations == {"tests/test_quick.py": 1.0} and learned.incomplete_files == [SLOW]
    with pytest.raises(ValueError, match="only part of tests/test_slow.py"):
        learn_junit_timings([first], repo)


def test_cpu_weights_count_only_the_part_a_shard_runs(repo: Path) -> None:
    plan(repo, "--parallel-path", SLOW)

    assert json.loads((repo / "splits/ci-esta-cpu.json").read_text()) == [30.0] * SHARDS


def test_without_split_files_the_plan_is_unchanged(repo: Path) -> None:
    (repo / "impact.json").write_text(json.dumps({"test_roots": ["tests"]}))
    assert "split=" not in plan(repo)
    assert run_pool(repo, pool=(1, 2)) == 0

    assert not list((repo / "splits").glob("*.args"))
    assert (repo / "pytest-status-group-1").read_text() == "0\n"


@pytest.mark.parametrize("args", [["--split-config", "missing.json", "--exact-files"], ["--split-config", "impact.json"]])
def test_an_unusable_split_config_stops_planning(repo: Path, args: list[str]) -> None:
    result = subprocess.run([*CLI, "plan", "--shards", "2", "--output-dir", "splits", *args], cwd=repo,
                            capture_output=True, text=True)
    assert result.returncode == 2 and "--split-config" in result.stderr


def part(index: int, *, count: int = 2, kept: int = 2, total: int = 4, digest: str = "d") -> PartRecord:
    return PartRecord(path=SLOW, index=index, count=count, kept=kept, total=total, digest=digest)


@pytest.mark.parametrize(("records", "message"), [
    ([part(1), part(2, count=3)], "number of parts"),
    ([part(1), part(1)], "more than once"),
    ([part(1), part(2, digest="other")], "different cases"),
    ([part(1), part(2, kept=1)], "3 of 4"),
])
@pytest.mark.parametrize("whole_plan", [True, False])
def test_contradictory_parts_never_pass(records: list[PartRecord], message: str, whole_plan: bool) -> None:
    with pytest.raises(ValueError, match=message):
        verify_parts(records, whole_plan=whole_plan)


def test_a_missing_part_fails_only_the_check_over_the_whole_plan() -> None:
    assert verify_parts([part(1), part(2)], whole_plan=True) == []
    assert verify_parts([part(2)], whole_plan=False) == [SLOW]
    with pytest.raises(ValueError, match="no shard ran part 1 of 2"):
        verify_parts([part(2)], whole_plan=True)
