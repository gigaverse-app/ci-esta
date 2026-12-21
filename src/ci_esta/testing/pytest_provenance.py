"""Attach execution identity to JUnit at its producer, including xdist's controller.

No network calls or local-run changes. Report consumers can distinguish freshly
executed XML from reports retained by an earlier workflow attempt.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Generator
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol
from xml.etree.ElementTree import Element, SubElement, tostring

import pytest

try:
    from xdist import is_xdist_worker
except ImportError:
    is_xdist_worker = None

from ci_esta.measurements import (
    MeasurementIdentity,
    OperationMarker,
    WorkloadActivity,
    format_operation_marker,
)
from ci_esta.testing.junit import EXECUTION_PROPERTY, _parse_junit
from ci_esta.testing.persistence import write_atomic_text


class _TerminalWriter(Protocol):
    def write_line(self, line: str | bytes, **markup: bool) -> None: ...

SHARD_EVIDENCE_ENV = "CI_ESTA_SHARD_EVIDENCE_PATH"
IDENTITY = pytest.StashKey[MeasurementIdentity]()
_START_MONO = pytest.StashKey[float]()
_START_UTC = pytest.StashKey[datetime]()
_IS_WORKER = pytest.StashKey[bool]()


def _is_worker(session: pytest.Session) -> bool:
    return is_xdist_worker is not None and is_xdist_worker(session)


def pytest_configure(config: pytest.Config) -> None:
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return
    try:
        config.stash[IDENTITY] = MeasurementIdentity.from_environment(required=True)
    except (ValueError, OSError):
        # Optional scheduling evidence must not change test outcomes.
        return


def pytest_sessionstart(session: pytest.Session) -> None:
    worker = _is_worker(session)
    session.config.stash[_IS_WORKER] = worker
    session.config.stash[_START_MONO] = time.monotonic()
    session.config.stash[_START_UTC] = datetime.now(timezone.utc)
    evidence_path = os.environ.get(SHARD_EVIDENCE_ENV)
    if evidence_path and not session.config.option.collectonly and not worker:
        try:
            Path(evidence_path).unlink(missing_ok=True)
        except OSError:
            return


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> Generator[None, None, None]:
    # Enclose the JUnit plugin's writer, then annotate only a successful session.
    yield
    # Child pytest controllers can inherit a parent's worker environment. Use
    # xdist's session identity, not those inherited environment variables.
    if _is_worker(session):
        return
    start_mono = session.config.stash.get(_START_MONO, None)
    elapsed = max(0.0, time.monotonic() - start_mono) if start_mono is not None else None
    evidence_path = os.environ.get(SHARD_EVIDENCE_ENV)
    if evidence_path and not session.config.option.collectonly and elapsed is not None:
        try:
            payload = json.dumps({
                "activity": WorkloadActivity.PYTEST.value,
                "session_seconds": round(elapsed, 6),
                "exit_code": int(exitstatus),
            })
            write_atomic_text(payload + "\n", Path(evidence_path))
        except OSError:
            pass
    identity = session.config.stash.get(IDENTITY, None)
    destination = session.config.getoption("xmlpath", default=None)
    if identity is None or not destination or exitstatus != 0:
        return
    path = Path(destination)
    root = _parse_junit(path)
    if root is None:
        return
    for suite in root.iter("testsuite"):
        properties = suite.find("properties")
        if properties is None:
            properties = Element("properties")
            suite.insert(0, properties)
        for prop in list(properties):
            if prop.get("name") == EXECUTION_PROPERTY:
                properties.remove(prop)
        SubElement(properties, "property", name=EXECUTION_PROPERTY, value=identity.model_dump_json())
    try:
        write_atomic_text(tostring(root, encoding="unicode"), path)
    except OSError:
        return


def pytest_terminal_summary(terminalreporter: _TerminalWriter, exitstatus: int, config: pytest.Config) -> None:
    if (
        os.environ.get("GITHUB_ACTIONS") != "true"
        or os.environ.get(SHARD_EVIDENCE_ENV)
        or config.option.collectonly
        or config.stash.get(_IS_WORKER, False)
    ):
        return
    identity = config.stash.get(IDENTITY, None)
    started_at = config.stash.get(_START_UTC, None)
    if identity is None or started_at is None:
        return
    completed_at = datetime.now(timezone.utc)
    if completed_at < started_at:
        completed_at = started_at
    start_mono = config.stash.get(_START_MONO, None)
    elapsed = max(0.0, time.monotonic() - start_mono) if start_mono is not None else None
    outcome = "passed" if exitstatus == 0 else ("no_tests" if exitstatus == 5 else "failed")
    try:
        marker = OperationMarker(
            **identity.model_dump(),
            activity=WorkloadActivity.PYTEST,
            producer="pytest",
            job=os.environ.get("GITHUB_JOB") or None,
            runner_name=os.environ.get("RUNNER_NAME") or None,
            started_at=started_at,
            completed_at=completed_at,
            duration_seconds=round(elapsed, 6) if elapsed is not None else None,
            pytest_seconds=round(elapsed, 6) if elapsed is not None else None,
            outcome=outcome,
        )
        terminalreporter.write_line(format_operation_marker(marker))
    except (ValueError, OSError):
        return
