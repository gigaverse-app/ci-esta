"""
Summarize pytest shard timings from JUnit XML artifacts.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from collections.abc import Callable, Collection, Iterator
from pathlib import Path, PurePosixPath, PureWindowsPath

# Element is imported for type annotations only; defusedxml does not re-export
# it, and all parsing below goes through defusedxml. The stdlib class itself
# is inert data, not a parser entry point.
# nosemgrep: python.lang.security.use-defused-xml.use-defused-xml
from xml.etree.ElementTree import Element

import defusedxml.ElementTree as ET
from defusedxml.common import DefusedXmlException
from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt, computed_field, model_validator

from ci_esta.measurements import MeasurementIdentity
from ci_esta.testing.persistence import write_atomic_text
from ci_esta.timing import format_duration as format_duration

DEFAULT_CANARY_MAX_FILES = 5
EXECUTION_PROPERTY = "ci-esta.execution"
DESELECTED_FILE_PROPERTY = "ci-esta.deselected-file"
#: Written by pytest-selective when a session ran only part of a file, as FILE=INDEX/COUNT.
FILE_PART_PROPERTY = "pytest-selective.part"
#: What `JUnitCounts` keeps of the failures: this many names, each of at most this many characters.
MAX_FAILED_NAMES = 20
MAX_FAILED_NAME = 200
MAX_FAILED_FILES = 1000


def junit_report_identity(path: Path) -> MeasurementIdentity | None:
    """Read execution provenance written by pytest, never infer it from file time.

    Every suite must carry the same identity. Downloading or copying a report
    preserves this property, so a reporting-only rerun cannot refresh its origin.
    """
    root = _parse_junit(path)
    if root is None:
        return None
    identities = []
    for suite in root.iter("testsuite"):
        values = [p.get("value", "") for p in suite.findall("./properties/property")
                  if p.get("name") == EXECUTION_PROPERTY]
        if len(values) != 1:
            return None
        try:
            identity = MeasurementIdentity.model_validate_json(values[0])
        except ValueError:
            return None
        if not identity.run_id or not identity.head_sha:
            return None
        identities.append(identity)
    return identities[0] if identities and all(item == identities[0] for item in identities) else None


class JUnitTimings(BaseModel):
    """
    Aggregate serial work and parallel critical-path time.
    """

    model_config = ConfigDict(frozen=True)

    total_seconds: float
    wall_seconds: float


class PytestFailureCanaryPlan(BaseModel):
    """
    Whole test files selected from terminal failures in prior JUnit reports.
    """

    model_config = ConfigDict(frozen=True)

    selected_files: list[str]
    failing_file_count: int
    terminal_failure_count: int
    truncated: bool
    stale_file_count: int
    invalid_path_count: int
    report_count: int
    valid_report_count: int
    invalid_report_count: int

    @computed_field
    @property
    def selected_file_count(self) -> int:
        return len(self.selected_files)

    @computed_field
    @property
    def has_files(self) -> bool:
        return bool(self.selected_files)


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _parse_junit(path: Path) -> Element | None:
    try:
        return ET.parse(path).getroot()
    except (DefusedXmlException, ET.ParseError, OSError):
        return None


#: Test file suffixes a prior-failure report may name, per runner. Bun reports name the file directly.
PYTEST_SUFFIXES = (".py",)
BUN_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".mts", ".cts")


def _safe_relative_test_path(value: str | None, suffixes: tuple[str, ...] = PYTEST_SUFFIXES) -> str | None:
    if not value:
        return None
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        return None
    normalized = value.replace("\\", "/")
    while normalized.startswith("./"):
        normalized = normalized[2:]
    path = PurePosixPath(normalized)
    if (
        normalized.startswith("-")
        or path.is_absolute()
        or PureWindowsPath(normalized).is_absolute()
        or ".." in path.parts
        or path.suffix not in suffixes
    ):
        return None
    return path.as_posix()


def _suite_deselections(suite: Element) -> set[str]:
    return {
        path for prop in suite.findall("./properties/property") if prop.get("name") == DESELECTED_FILE_PROPERTY
        if (path := _safe_relative_test_path(prop.get("value"))) is not None
    }


def _suite_parts(suite: Element) -> dict[str, tuple[int, int]]:
    """The part of each divided file this suite covers, as (index, count)."""
    parts = {}
    for prop in suite.findall("./properties/property"):
        if prop.get("name") == FILE_PART_PROPERTY:
            path, _, fraction = prop.get("value", "").rpartition("=")
            index, _, count = fraction.partition("/")
            parts[_safe_relative_test_path(path) or path] = (int(index), int(count))
    return parts


def reported_deselections(paths: list[Path]) -> set[str]:
    """Read explicit lane hints only from successful shard reports, including without a checkout."""
    files: set[str] = set()
    for path in paths:
        root = _parse_junit(path)
        if root is None or _local_name(root.tag) not in {"testsuite", "testsuites"}:
            raise ValueError(f"missing or invalid JUnit report: {path}")
        if any(e.tag in {"failure", "error"} or e.get("errors", "0") != "0" or e.get("failures", "0") != "0"
               for e in root.iter()):
            continue
        for suite in root.iter("testsuite"):
            files.update(_suite_deselections(suite))
    return files


def _is_current_test_file(file_path: str, working_directory: Path) -> bool:
    """
    Keep prior evidence only when it resolves to a current in-workspace file.
    """
    workspace = working_directory.resolve()
    try:
        candidate = (workspace / file_path).resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    # Enforcement point: prior-run evidence may only name a real file inside
    # the current checkout; stale and escaping paths must fail open.
    return candidate.is_relative_to(workspace) and candidate.is_file()


def _testcase_file_path(
    testcase: Element, working_directory: Path, suffixes: tuple[str, ...] = PYTEST_SUFFIXES
) -> str | None:
    """
    Resolve a testcase to a safe current file across pytest JUnit families.

    Progressively trim the dotted classname until it names a current Python
    module (which also handles class-based tests). ``xunit1`` reports also
    include ``file``; it is the fallback when the classname does not resolve.
    """
    # ``file`` names where the test function is defined. For a case inherited
    # from a library base class or generated by a plugin that is a file under
    # site-packages, while ``classname`` still names the module pytest collected.
    # That module is the pytest argument, so it wins whenever it resolves.
    declared = testcase.get("file")
    classname = testcase.get("classname")
    if classname and all(part.isidentifier() for part in classname.split(".")):
        parts = classname.split(".")
        # Enforcement point: only a dotted Python identifier that resolves to an
        # existing in-workspace module may become a pytest argument. Trimming is
        # what separates an optional xUnit2 class suffix from the module path.
        for length in range(len(parts), 0, -1):
            candidate = _safe_relative_test_path(f"{'/'.join(parts[:length])}.py")
            if candidate is not None and _is_current_test_file(candidate, working_directory):
                return candidate
    return _safe_relative_test_path(declared, suffixes) if declared is not None else None


class TestFiles:
    """The tracked files of a repository, to find the one that a test case is in.

    pytest writes `a/b.py` as `a.b`, seen from a root that the report does not name, and puts classes behind it.
    """

    __test__ = False  # Not a test class for pytest.

    def __init__(self, files: Collection[str]) -> None:
        # The one file for a dotted name, seen from any folder; `None` for several files.
        self._named: dict[str, str | None] = {}
        for file in files:
            if "." in file.rpartition("/")[2]:
                for name in self._dotted(file.removesuffix(".py")):
                    self._named[name] = None if name in self._named else file
        folders = {file[:slash.start()] for file in files for slash in re.finditer("/", file)}
        self._folders = {name for folder in folders for name in self._dotted(folder)}

    @staticmethod
    def _dotted(path: str) -> Iterator[str]:
        while path:
            yield path.replace("/", ".")
            path = path.partition("/")[2]

    def of(self, case: Element) -> str | None:
        """The one file that fits, or `None` when none or several do."""
        # For a file or folder that it could not load, pytest leaves `classname` empty and puts that in `name`.
        not_loaded = case.get("classname") == "" and any(e.get("message") == "collection failure" for e in case)
        name = case.get("name" if not_loaded else "classname", "")
        path = case.get("file", "")
        # A `.py` in `file` is where the function is written, for an inherited test another file.
        if not path or path.endswith(".py"):
            path = name if "/" in name else ""  # Some runners put the path in `classname`.
        if path:
            path = path.replace("\\", "/").removeprefix("./")
            file = self._named.get(path.removesuffix(".py").replace("/", "."))
            return file if file and f"/{file}".endswith(f"/{path}") else None
        if not_loaded and name in self._folders:
            return None
        if name == "pytest" and case.get("name") == "internal":  # An error of pytest itself.
            return None
        while name not in self._named:
            name, _, dropped = name.rpartition(".")
            if not (dropped.isidentifier() and dropped[0].isupper()):  # Only a class, by its capital.
                return None
        file = self._named[name]
        return file if file and file.endswith(".py") else None


class JUnitCounts(BaseModel):
    """How the test cases of one JUnit report ended."""

    model_config = ConfigDict(frozen=True, strict=True)

    total: NonNegativeInt
    failed: NonNegativeInt
    skipped: NonNegativeInt
    failed_names: list[str] = Field(max_length=MAX_FAILED_NAMES)
    #: Failed tests per file, the most first. What is missing up to `failed` has no file that is known.
    failed_files: dict[str, PositiveInt] = Field(default={}, max_length=MAX_FAILED_FILES)

    @model_validator(mode="after")
    def _adds_up(self) -> JUnitCounts:
        if self.failed + self.skipped > self.total:
            raise ValueError("more failed and skipped tests than tests")
        if sum(self.failed_files.values()) > self.failed:
            raise ValueError("more failed tests in files than failed tests")
        return self

    @computed_field
    @property
    def passed(self) -> int:
        return self.total - self.failed - self.skipped


def junit_counts(
    path: Path, clean_name: Callable[[str], str] = str, files: TestFiles | None = None
) -> JUnitCounts | None:
    """Count the test cases, or return `None` when the report does not say.

    `clean_name` sees a whole name, before the cut. `files` finds the files of the failed tests.
    """
    try:
        root = _parse_junit(path)
    except (LookupError, ValueError):  # An encoding that the parser does not know.
        return None
    if root is None or _local_name(root.tag) not in {"testsuite", "testsuites"}:
        return None
    total = skipped = 0
    failed: list[Element] = []
    for case in root.iter():
        if _local_name(case.tag) != "testcase":
            continue
        total += 1
        results = {_local_name(child.tag) for child in case}
        if results & {"failure", "error"}:
            failed.append(case)
        elif "skipped" in results:
            skipped += 1
    names = [clean_name("::".join(filter(None, (case.get("classname"), case.get("name")))))[:MAX_FAILED_NAME]
             for case in failed[:MAX_FAILED_NAMES]]
    placed = Counter(filter(None, map(files.of, failed))) if files else Counter()
    return JUnitCounts(total=total, failed=len(failed), skipped=skipped, failed_names=names,
                       failed_files=dict(placed.most_common(MAX_FAILED_FILES)))


def junit_file_duration(path: Path) -> float | None:
    """
    Return the sum of top-level suite durations in one shard artifact.
    """
    root = _parse_junit(path)
    if root is None:
        return None

    suites = (
        [root]
        if _local_name(root.tag) == "testsuite"
        else [child for child in root if _local_name(child.tag) == "testsuite"]
    )
    durations: list[float] = []
    for suite in suites:
        value = suite.get("time")
        if value is None:
            continue
        try:
            durations.append(float(value))
        except ValueError:
            continue
    return sum(durations) if durations else None


class LearnedTimings(BaseModel):
    """Per-file scheduling hints, never proof of test completeness."""

    model_config = ConfigDict(frozen=True)
    durations: dict[str, float]
    unmapped_cases: int
    skipped_cases: int
    #: Files these reports cover only in part. They are absent from `durations`.
    incomplete_files: list[str] = []


def learn_junit_timings(paths: list[Path], working_directory: Path = Path(".")) -> LearnedTimings:
    """Learn file costs from successful, disjoint JUnit reports.

    Unknown files remain absent so the planner applies its unknown-file fallback.
    A partial suite may teach costs for observed files, but cannot prove coverage
    or authorize skipping a test. Keep separate manifests for different lanes.
    A file run in parts is learned only when every part is reported exactly once.
    """
    if not paths or len({path.resolve() for path in paths}) != len(paths):
        raise ValueError("provide at least one report, without duplicate paths")
    durations: Counter[str] = Counter()
    unmapped = skipped = 0
    parts: dict[str, list[tuple[int, int]]] = {}
    whole: set[str] = set()
    for path in paths:
        root = _parse_junit(path)
        if root is None or _local_name(root.tag) not in {"testsuite", "testsuites"}:
            raise ValueError(f"missing or invalid JUnit report: {path}")
        reported = {file: part for suite in root.iter("testsuite") for file, part in _suite_parts(suite).items()}
        for file, part in reported.items():
            parts.setdefault(file, []).append(part)
        for element in root.iter():
            if _local_name(element.tag) in {"testsuite", "testsuites"}:
                if _local_name(element.tag) == "testsuite":
                    for file in _suite_deselections(element):
                        if _is_current_test_file(file, working_directory):
                            durations.setdefault(file, 0.0)
                for attribute in ("failures", "errors"):
                    try:
                        count = int(element.get(attribute, "0"))
                    except ValueError as exc:
                        raise ValueError(f"invalid {attribute} count in {path}") from exc
                    if count != 0:
                        raise ValueError(f"unsuccessful JUnit report: {path}")
            if _local_name(element.tag) != "testcase":
                continue
            if any(_local_name(child.tag) in {"failure", "error"} for child in element):
                raise ValueError(f"unsuccessful JUnit report: {path}")
            if any(_local_name(child.tag) == "skipped" for child in element):
                skipped += 1
                continue
            try:
                duration = float(element.attrib["time"])
            except (KeyError, ValueError) as exc:
                raise ValueError(f"missing or invalid testcase duration in {path}") from exc
            if not math.isfinite(duration) or duration < 0:
                raise ValueError(f"non-finite or negative testcase duration in {path}")
            file_path = _testcase_file_path(element, working_directory)
            if file_path is None or not _is_current_test_file(file_path, working_directory):
                unmapped += 1
                continue
            durations[file_path] += duration
            if file_path not in reported:
                whole.add(file_path)
    incomplete = sorted(
        file for file, found in parts.items()
        if file in whole or sorted(found) != [(index, len(found)) for index in range(1, len(found) + 1)]
    )
    for file in incomplete:
        durations.pop(file, None)
    if not durations:
        if incomplete:
            raise ValueError(f"these reports cover only part of {', '.join(incomplete)}; learn from every shard together")
        raise ValueError("no current test files with usable durations")
    return LearnedTimings(durations=dict(sorted(durations.items())), unmapped_cases=unmapped, skipped_cases=skipped,
                          incomplete_files=incomplete)


def write_learned_timings(timings: LearnedTimings, output: Path) -> None:
    """Atomically replace a hint manifest only after every report validates."""
    write_atomic_text(json.dumps(timings.durations, indent=2, allow_nan=False) + "\n", output)


def plan_failure_canary(
    paths: list[Path],
    max_files: int = DEFAULT_CANARY_MAX_FILES,
    working_directory: Path = Path("."),
    suffixes: tuple[str, ...] = PYTEST_SUFFIXES,
) -> PytestFailureCanaryPlan:
    """
    Select whole files with prior terminal failures, most failures first.

    A terminal pytest failure is a testcase containing a ``failure`` or
    ``error`` element. Passed and skipped cases do not enter the canary.
    """
    if max_files < 1:
        raise ValueError("max_files must be at least 1")

    failure_counts: Counter[str] = Counter()
    terminal_failure_count = 0
    invalid_path_count = 0
    valid_report_count = 0
    for report_path in paths:
        root = _parse_junit(report_path)
        if root is None or _local_name(root.tag) not in {"testsuite", "testsuites"}:
            continue
        valid_report_count += 1
        for testcase in root.iter():
            if _local_name(testcase.tag) != "testcase":
                continue
            terminal = any(_local_name(child.tag) in {"failure", "error"} for child in testcase)
            if not terminal:
                continue
            terminal_failure_count += 1
            file_path = _testcase_file_path(testcase, working_directory, suffixes)
            if file_path is None:
                invalid_path_count += 1
                continue
            failure_counts[file_path] += 1

    stale_files = {file_path for file_path in failure_counts if not _is_current_test_file(file_path, working_directory)}
    runnable_counts = {file_path: count for file_path, count in failure_counts.items() if file_path not in stale_files}
    ordered_files = sorted(runnable_counts, key=lambda file_path: (-runnable_counts[file_path], file_path))
    return PytestFailureCanaryPlan(
        selected_files=ordered_files[:max_files],
        failing_file_count=len(failure_counts),
        terminal_failure_count=terminal_failure_count,
        truncated=len(ordered_files) > max_files,
        stale_file_count=len(stale_files),
        invalid_path_count=invalid_path_count,
        report_count=len(paths),
        valid_report_count=valid_report_count,
        invalid_report_count=len(paths) - valid_report_count,
    )


def write_pytest_paths_file(paths: list[str], output: Path) -> None:
    """
    Write pytest paths as a newline-delimited file, empty when there are none.
    """
    output.parent.mkdir(parents=True, exist_ok=True)
    content = "\n".join(paths)
    output.write_text(f"{content}\n" if content else "", encoding="utf-8")


def write_failure_canary_file(plan: PytestFailureCanaryPlan, output: Path) -> None:
    """
    Write selected files as newline-delimited pytest arguments.
    """
    write_pytest_paths_file(plan.selected_files, output)


def format_failure_canary_summary(
    plan: PytestFailureCanaryPlan,
    expected_report_count: int | None = None,
) -> str:
    """
    Format stable planner diagnostics for CLI and composite-action logs.
    """
    report_counts = f"{plan.valid_report_count}/{plan.report_count}"
    if expected_report_count is not None:
        report_counts = f"{report_counts}/{expected_report_count}"
    return (
        f"selected_files={plan.selected_file_count} failing_files={plan.failing_file_count} "
        f"terminal_failures={plan.terminal_failure_count} truncated={str(plan.truncated).lower()} "
        f"reports={report_counts} stale_files={plan.stale_file_count} "
        f"invalid_paths={plan.invalid_path_count}"
    )


def summarize_junit_timings(paths: list[Path]) -> JUnitTimings:
    """
    Return total test time and slowest-shard wall time.
    """
    shard_durations = [duration for path in paths if (duration := junit_file_duration(path)) is not None]
    return JUnitTimings(total_seconds=sum(shard_durations), wall_seconds=max(shard_durations, default=0.0))
