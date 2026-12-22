"""
Opt-in pytest plugin proving exhaustive execution, not merely a JUnit file.

Load with ``-p ci_esta.testing.pytest_completion --completion-receipt=PATH``.
Consumers verify every shard receipt and report before publishing a completion step.

``--completion-accept-all-deselected`` lets a lane's own filter empty a shard: a planner that
packs whole files by duration can give one shard only files the lane's ``-m``/``-k`` expression
deselects, and pytest reports that as exit 5. With the option, a fully executed session that
collected at least one item and deselected every one exits 0 instead. A session that collected
nothing still exits 5, so an empty or wrong manifest keeps failing.
"""

from __future__ import annotations

import os
from collections.abc import Generator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from _pytest.junitxml import xml_key

from ci_esta.testing.junit import DESELECTED_FILE_PROPERTY
from ci_esta.testing.shard_parts import SHARD_ARGUMENTS_ENV, PartRecord, receipt_text

if TYPE_CHECKING:
    from pytest_selective.file_parts import CollectedPart

_EXECUTION_COMPLETED = pytest.StashKey[bool]()
_DESELECTED = pytest.StashKey[int]()
_DESELECTED_FILES = pytest.StashKey[set[str]]()


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--record-deselected-files", action="store_true",
                     help="Include wholly deselected files as scheduling hints for this marker lane in JUnit XML")
    parser.addoption("--completion-receipt", default=None, help="Write raw exit status only after exhaustive execution")
    parser.addoption(
        "--completion-accept-all-deselected",
        action="store_true",
        default=False,
        help="Exit 0, not 5, when tests were collected and the lane's filters deselected every one",
    )


def _given_parts(config: pytest.Config) -> list[str]:
    # Absent when pytest-selective is not installed, or predates parts.
    return config.getoption("selective_part", default=None) or []


def _collected_parts(config: pytest.Config) -> list[CollectedPart]:
    if not _given_parts(config):
        return []
    from pytest_selective.plugin import collected_parts

    return collected_parts(config)


def pytest_configure(config: pytest.Config) -> None:
    receipt = config.getoption("completion_receipt")
    if not receipt or hasattr(config, "workerinput"):
        return
    # Removed so that a pytest session started by a test is not held to this shard's plan.
    planned = os.environ.pop(SHARD_ARGUMENTS_ENV, None)
    given = {f"--selective-part={part}" for part in _given_parts(config)}
    if planned is not None and set(planned.splitlines()) != given:
        # This stops pytest before pytest_sessionstart, which removes an earlier run's receipt.
        Path(receipt).unlink(missing_ok=True)
        raise pytest.UsageError(
            f"this shard's plan divides a test file: pass pytest the arguments in its group-N.args file "
            f"(planned: {planned.split()}, given: {sorted(given)})"
        )


def pytest_sessionstart(session: pytest.Session) -> None:
    session.config.stash[_EXECUTION_COMPLETED] = False
    session.config.stash[_DESELECTED] = 0
    receipt = session.config.getoption("completion_receipt")
    if receipt:
        Path(receipt).unlink(missing_ok=True)


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtestloop(session: pytest.Session) -> Generator[None, bool | None, bool | None]:
    # Only normal return from the entire execution hook proves completion.
    # pytest.exit can request 0/1/5 without setting shouldstop or shouldfail;
    # its exception must propagate past this yield without issuing proof.
    result = yield
    session.config.stash[_EXECUTION_COMPLETED] = not session.config.option.collectonly
    config = session.config
    candidates = config.stash.get(_DESELECTED_FILES, set())
    if candidates and not (config.option.collectonly or session.testsfailed or session.shouldstop or session.shouldfail):
        reporter = config.stash.get(xml_key, None)
        if reporter is not None:
            selected = {item.nodeid.partition("::")[0] for item in session.items}
            # An empty part says nothing about the file unless the filter left no case for any part.
            for collected in _collected_parts(config):
                if collected.total:
                    file = (config.invocation_params.dir / collected.part.path).resolve()
                    selected.add(Path(os.path.relpath(file, config.rootpath.resolve())).as_posix())
            for path in sorted(candidates - selected):
                reporter.add_global_property(DESELECTED_FILE_PROPERTY, path)
    return result


def pytest_deselected(items: list[pytest.Item]) -> None:
    # Every built-in and plugin deselection (-m, -k, --deselect) reports here.
    if items:
        config = items[0].config
        config.stash[_DESELECTED] = config.stash.get(_DESELECTED, 0) + len(items)
        if (
            config.getoption("record_deselected_files") and config.option.markexpr
            and not (config.option.keyword or config.option.deselect or config.getoption("lf", default=False))
            and all("::" not in str(arg) for arg in config.args)
        ):
            config.stash.setdefault(_DESELECTED_FILES, set()).update(item.nodeid.partition("::")[0] for item in items)


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    receipt = session.config.getoption("completion_receipt")
    completed = session.config.stash.get(_EXECUTION_COMPLETED, False)
    given, parts = _given_parts(session.config), _collected_parts(session.config)
    if given:
        # pytest-selective has already turned the 5 of an empty part into 0.
        exitstatus = int(session.exitstatus)
        completed = completed and len(parts) == len(given)
    if (
        session.config.getoption("completion_accept_all_deselected")
        and completed
        and exitstatus == pytest.ExitCode.NO_TESTS_COLLECTED
        and session.testscollected == 0
        and session.config.stash.get(_DESELECTED, 0) > 0
    ):
        # pytest returns session.exitstatus after this hook, so the shard command and receipt agree.
        session.exitstatus = pytest.ExitCode.OK
        exitstatus = int(pytest.ExitCode.OK)
    # Exit 1 alone also describes --maxfail/-x. Those sessions leave unexecuted
    # tests, so their valid-looking JUnit must NEVER authorize incremental reuse.
    if receipt and completed and not session.shouldfail and not session.shouldstop and exitstatus in {0, 1, 5}:
        records = [PartRecord(path=each.part.path, index=each.part.index, count=each.part.count,
                              kept=each.kept, total=each.total, digest=each.digest) for each in parts]
        Path(receipt).write_text(receipt_text(exitstatus, records), encoding="utf-8")
