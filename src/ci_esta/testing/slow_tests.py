"""The slowest tests and repeated setup, from times already recorded. Runs no test and proves nothing about one."""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from collections.abc import Hashable, Iterable
from pathlib import Path

from pydantic import BaseModel

from ci_esta.testing.junit import _local_name, _parse_junit
from ci_esta.testing.report_dialects import DIALECTS
from ci_esta.testing.terminal_text import printable
from ci_esta.testing.timing_history import owner

MIN_SHARE = 0.01
MIN_SECONDS = 1.0
MIN_SETUP_SECONDS = 0.1
DEFAULT_LIMIT = 20

FUNCTION = re.compile(r"\w+(?=\[|@|\Z)")
DURATIONS_HEADER = re.compile(r"=+ slowest (?:(\d{1,9}) )?(?:test )?durations =+")
DURATION = re.compile(r"(\d{1,9}\.\d\d)s (setup|call|teardown) +(\S.*)")
HIDDEN_DURATIONS = re.compile(r"\((?:0\.00|\d{1,9}) durations (?:< (\d+(?:\.\d+)?(?:e[+-]\d+)?)s )?hidden")
DURATIONS_END = re.compile(r"=|---|___|.* in \d+\.\d\ds")


class TimeShare(BaseModel, frozen=True):
    """The time of one test function, or of one file."""
    name: str
    cases: int
    seconds: float
    longest_seconds: float
    share: float


class Ranking(BaseModel, frozen=True):
    """The rows worth reading. `qualifying` also counts those not shown; `share` is of the rows shown, together."""
    qualifying: int
    share: float
    rows: list[TimeShare]


class SetupTime(BaseModel, frozen=True):
    """Costly setup and teardown of one file, or of the whole run. `repeated_seconds` is the most sharing could save."""
    name: str
    tests: int
    seconds: float
    repeated_seconds: float


class SetupReport(BaseModel, frozen=True):
    """Repeated setup. The numbers are the least there is unless `complete`."""
    complete: bool
    files: int
    qualifying: int
    whole_run: SetupTime
    rows: list[SetupTime]


class SlowTestReview(BaseModel, frozen=True):
    """Everything `ci-esta-pytest slow` found. `setup` is None when no pytest output was given: not known, not zero."""
    reports: int
    cases: int
    seconds: float
    failed_results: int
    failed_seconds: float
    skipped_results: int
    skipped_seconds: float
    untimed_results: int
    cases_without_file: int
    min_share: float = MIN_SHARE
    min_seconds: float = MIN_SECONDS
    min_setup_seconds: float = MIN_SETUP_SECONDS
    tests: Ranking
    files: Ranking
    setup: SetupReport | None = None


def _averages(runs: Iterable[Iterable[tuple[Hashable, float]]]) -> dict[tuple, float]:
    """One time per (key, number): equal keys in one run all ran, but in several runs they are repeats of one."""
    times: defaultdict[tuple, list[float]] = defaultdict(list)
    for run in runs:
        seen: Counter[Hashable] = Counter()
        for key, seconds in run:
            seen[key] += 1
            times[key, seen[key]].append(seconds)
    return {key: sum(values) / len(values) for key, values in times.items()}


def _usable_seconds(value: str | None) -> float | None:
    try:
        return seconds if 0 <= (seconds := float(value or "")) < math.inf else None
    except ValueError:
        return None


def _counted_cases(path: Path, working_directory: Path, files: dict[tuple, str | None],
                   left_out: Counter[str]) -> list[tuple[tuple[str | None, str, str], float]]:
    """The passing, timed cases of one report as (file, classname, name). Adds the others to `left_out`."""
    root = _parse_junit(path)
    if root is None or _local_name(root.tag) not in {"testsuite", "testsuites"}:
        raise ValueError(f"missing or invalid JUnit report: {path}")
    counted = []
    for case in (element for element in root.iter() if _local_name(element.tag) == "testcase"):
        name, classname, seconds = case.get("name", ""), case.get("classname", ""), _usable_seconds(case.get("time"))
        results = {_local_name(child.tag) for child in case}
        if results & {"failure", "error", "skipped"}:
            result = "failed" if results & {"failure", "error"} else "skipped"
            left_out[result] += 1
            left_out[f"{result} seconds"] += seconds or 0
        elif seconds is None:
            left_out["untimed"] += 1
        else:
            if (source := (classname, case.get("file"))) not in files:  # the lookup touches the disk
                # Resolve explicit non-Python file declarations (Bun) before dotted classname
                # lookups (pytest) so a Bun describe block cannot collide with a Python module,
                # while pytest inherited-class tests (whose `file` is `.py`) still resolve via pytest.
                files[source] = next(
                    (
                        resolved
                        for name in ("bun", "pytest")
                        if (resolved := DIALECTS[name].test_file(case, working_directory)) is not None
                    ),
                    None,
                )
            counted.append(((files[source], classname, name), seconds))
    return counted


def _test_label(file: str | None, classname: str, name: str) -> str:
    """The test function of a case, without its parameters, which can hold any text."""
    if file is None or file.endswith(".py"):
        name = function[0] if (function := FUNCTION.match(name)) else name
    if file and file.endswith(".py"):
        module = file.removesuffix(".py").replace("/", ".")
        if classname == module:
            classname = ""
        elif classname.startswith(f"{module}."):
            classname = classname[len(module) + 1:].replace(".", "::")
    return "::".join(part for part in (file, classname, name) if part)


def _rank(times: Iterable[tuple[str, float]], total: float, limit: int) -> Ranking:
    groups: defaultdict[str, list[float]] = defaultdict(list)
    for label, value in times:
        groups[label].append(value)
    rows = []
    for label, values in groups.items():
        seconds = round(sum(values), 3)  # compared as rounded: ten times 0.1 is below 1 in floating point
        share = round(seconds / total, 4)
        if seconds >= MIN_SECONDS and share >= MIN_SHARE:
            rows.append(TimeShare(name=printable(label, stand_in=" "), cases=len(values), seconds=seconds,
                                  longest_seconds=round(max(values), 3), share=share))
    rows.sort(key=lambda row: (-row.seconds, row.name))
    shown = rows[:limit]
    return Ranking(qualifying=len(rows), share=round(sum(row.seconds for row in shown) / total, 4), rows=shown)


def _read_durations(path: Path) -> tuple[list[tuple[tuple[str, str], float]], bool]:
    """The (node id, phase) times of one pytest output, and whether every costly one is surely among them."""
    times: list[tuple[tuple[str, str], float]] = []
    found, reading, complete, most = False, False, False, 0
    with path.open(encoding="utf-8", errors="replace") as lines:
        for line in map(str.rstrip, lines):
            if header := DURATIONS_HEADER.fullmatch(line):
                # The last list wins: a failing test can print a pytest list of its own, before the real one.
                times, complete, most = [], not found, int(header[1] or 0)
                found = reading = True
            elif not reading or not line:
                continue
            elif duration := DURATION.fullmatch(line):
                times.append(((duration[3], duration[2]), float(duration[1])))
                if len(times) == most:  # pytest sorts them, so what it cut off is no longer than the last one
                    reading = False
                    complete = complete and float(duration[1]) < MIN_SETUP_SECONDS
            elif hidden := HIDDEN_DURATIONS.match(line):
                reading = False
                complete = complete and float(hidden[1] or 0) <= MIN_SETUP_SECONDS
            elif DURATIONS_END.match(line):
                reading = False
            else:
                complete = False
    if not found:
        raise ValueError(f"no list of slowest durations in {path}: run pytest with --durations=0")
    return times, complete and not reading


def _setup_time(file: str, phases: list[tuple[str, str, float]]) -> SetupTime:
    total = sum(seconds for *_, seconds in phases)
    longest = {phase: seconds for _, phase, seconds in sorted(phases, key=lambda item: item[2])}
    return SetupTime(name=printable(file, stand_in=" "), tests=len({node for node, *_ in phases}),
                     seconds=round(total, 3), repeated_seconds=round(total - sum(longest.values()), 3))


def _review_setup(pytest_outputs: list[Path], limit: int) -> SetupReport:
    outputs = [_read_durations(path) for path in pytest_outputs]
    phases: defaultdict[str, list[tuple[str, str, float]]] = defaultdict(list)
    for ((node, phase), _), seconds in _averages(times for times, _ in outputs).items():
        if phase != "call" and round(seconds, 3) >= MIN_SETUP_SECONDS:
            phases[owner(node)].append((node, phase, seconds))
    files = [_setup_time(file, costly) for file, costly in phases.items()]
    rows = sorted((file for file in files if file.repeated_seconds >= MIN_SECONDS),
                  key=lambda file: (-file.repeated_seconds, file.name))
    whole_run = SetupTime(name="whole run", tests=sum(file.tests for file in files),
                          seconds=round(sum(file.seconds for file in files), 3),
                          repeated_seconds=round(sum(file.repeated_seconds for file in files), 3))
    return SetupReport(complete=all(complete for _, complete in outputs), files=len(files), qualifying=len(rows),
                       whole_run=whole_run, rows=rows[:limit])


def review_slow_tests(junit_files: list[Path], pytest_outputs: list[Path], working_directory: Path = Path("."),
                      limit: int = DEFAULT_LIMIT) -> SlowTestReview:
    """Rank recorded times. The two inputs are never compared: they may come from different runs."""
    if limit < 1:
        raise ValueError("--limit must be at least 1")
    if len({path.resolve() for path in junit_files}) != len(junit_files):
        raise ValueError("name each JUnit report once")
    files, left_out = {}, Counter()
    cases = _averages(_counted_cases(path, working_directory, files, left_out) for path in junit_files)
    total = round(sum(cases.values()), 3)
    if math.isinf(total + left_out["failed seconds"] + left_out["skipped seconds"]):
        raise ValueError("the times in these reports are too large to add up")
    if not total:
        raise ValueError("no passing test with a time above zero in these reports")
    by_test = ((_test_label(*case), seconds) for (case, _), seconds in cases.items())
    by_file = ((case[0], seconds) for (case, _), seconds in cases.items() if case[0] is not None)
    return SlowTestReview(
        reports=len(junit_files), cases=len(cases), seconds=total,
        failed_results=left_out["failed"], failed_seconds=round(left_out["failed seconds"], 3),
        skipped_results=left_out["skipped"], skipped_seconds=round(left_out["skipped seconds"], 3),
        untimed_results=left_out["untimed"], cases_without_file=sum(case[0] is None for case, _ in cases),
        tests=_rank(by_test, total, limit), files=_rank(by_file, total, limit),
        setup=_review_setup(pytest_outputs, limit) if pytest_outputs else None)
