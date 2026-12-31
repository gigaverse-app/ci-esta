"""Run tests on this machine and keep a report for the tested commit on a branch of its own.

The reports are information for people. CI does not read them and skips nothing because of them.
"""

from __future__ import annotations

import argparse
import os
import platform
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, NonNegativeInt, computed_field

from ci_esta.git import git
from ci_esta.testing import report_branch
from ci_esta.testing.junit import JUnitCounts, junit_counts
from ci_esta.testing.report_branch import BRANCH, StoredFile, resolve
from ci_esta.timing import elapsed_seconds, format_duration

NOT_KEPT = 125  # What `timeout`, `env` and `docker run` return for a failure of their own.
INTERRUPTED = 130
JUNIT = "{junit}"
NOTICE = "This is information for people, not proof. CI does not read it and skips nothing because of it."

_ERRORS = (subprocess.CalledProcessError, OSError, ValueError)
_VERDICTS = {0: "passed", 1: "not passed", 3: "no report"}

UtcSecond = Annotated[AwareDatetime, AfterValidator(lambda time: time.astimezone(timezone.utc).replace(microsecond=0))]
ObjectId = Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
Outcome = Literal["passed", "failed", "changed", "no-tests"]


class LocalTestReport(BaseModel):
    """What one run of one command did on one commit."""

    model_config = ConfigDict(frozen=True, extra="ignore", strict=True)

    schema_version: Literal["ci-esta/local-tests/v1"]
    commit: ObjectId
    tree: ObjectId
    command: list[str] = Field(min_length=1)
    directory: str
    started_at: UtcSecond
    completed_at: UtcSecond
    exit_code: NonNegativeInt
    checkout_changed: bool
    tests: JUnitCounts | None
    system: str

    @computed_field
    @property
    def outcome(self) -> Outcome:
        if self.exit_code or (self.tests and self.tests.failed):
            return "failed"
        if self.checkout_changed:
            return "changed"
        if self.tests and self.tests.skipped == self.tests.total:
            return "no-tests"
        return "passed"


# Secrets and foreign text

_SECRET = r"(?:token|secret|passw|credential|authorization|api[-_]?key|access[-_]?key|private[-_]?key)"
_NAME = rf"(?<![\w.-])[\w.-]*{_SECRET}[\w.-]*"
_SECRET_NAME = re.compile(_SECRET, re.I)
_SECRET_OPTION = re.compile(rf"--?[\w.-]*{_SECRET}[\w.-]*", re.I)
_MASKS = (
    # `--password=value` is one argument, so all of it is the value.
    (re.compile(rf"^(-[\w.-]*{_SECRET}[\w.-]*=).*", re.I | re.S), r"\1***"),
    (re.compile(rf"({_NAME}=)(?:\\.|\"[^\"]*\"|'[^']*'|\S)*", re.I | re.S), r"\1***"),
    # A header: up to the quote that closes it, else all that follows.
    (re.compile(rf"(([\"']){_NAME}:\s)(?:\\.|(?!\2).)*(?:\2(?=\S).*)?|({_NAME}[\"']?:\s).*", re.I | re.S), r"\1\3***"),
    (re.compile(r"://[^\s/?#]*@"), "://***@"),
)


def _without_secrets(text: str, root: Path) -> str:
    """Replace what looks like a secret, and the paths that hold the user's name."""
    text = _utf8(text)
    values = {_utf8(value) for name, value in os.environ.items() if _SECRET_NAME.search(name) and len(value) >= 6}
    for value in sorted(values, key=len, reverse=True):
        text = text.replace(value, "***")
    for mask, shown in _MASKS:
        text = mask.sub(shown, text)
    for path, short in ((str(root), "."), (os.path.expanduser("~"), "~")):
        for spelling in {path, path.replace("\\", "/"), path.replace("/", "\\")} if len(path) > 1 else ():
            text = re.sub(re.escape(spelling) + r"(?![\w.-])", short, text)
    return text


def _utf8(text: str) -> str:
    return text.encode("utf-8", "replace").decode("utf-8")


def recorded_command(command: list[str], root: Path) -> list[str]:
    """The command as it is shown and kept: as typed, without what looks like a secret."""
    recorded: list[str] = []
    for index, arg in enumerate(command):
        is_value = index > 0 and _SECRET_OPTION.fullmatch(command[index - 1]) and not arg.startswith("-")
        recorded.append("***" if is_value else _without_secrets(arg, root))
    return recorded


def _clean(text: str, limit: int = 200) -> str:
    """Foreign text for a terminal: no control characters, and not endless."""
    shown = "".join(char if char.isprintable() else "?" for char in text[:limit + 1])
    return shown if len(shown) <= limit else shown[:limit - 3] + "..."


def _reason(error: Exception) -> str:
    """One line; for a failure of Git, its own last words."""
    if not isinstance(error, subprocess.CalledProcessError):
        return _clean(str(error), 300)
    lines = [_clean(line.strip()) for line in (error.stdout + error.stderr).splitlines() if line.strip()]
    return "; ".join(lines[-8:]) or f"git ended with code {error.returncode}"


def _say(text: str) -> None:
    print(f"ci-esta local-tests: {text}", file=sys.stderr, flush=True)


# The checkout

@dataclass(frozen=True)
class _Checkout:
    top: Path
    directory: str
    commit: str
    tree: str
    changes: list[str]


def _top() -> Path:
    return Path(git(Path.cwd(), "rev-parse", "--show-toplevel").removesuffix("\n"))


def _commit_and_tree(top: Path, name: str) -> tuple[str, str]:
    commit = resolve(top, f"{name}^{{commit}}")
    if commit is None:
        raise ValueError(f"{name}: not a commit in this clone; make or fetch it first")
    return commit, git(top, "rev-parse", f"{commit}^{{tree}}").strip()


def _look() -> _Checkout:
    top = _top()
    commit, tree = _commit_and_tree(top, "HEAD")
    prefix = git(Path.cwd(), "rev-parse", "--show-prefix").removesuffix("\n").removesuffix("/")
    return _Checkout(top, _utf8(prefix) or ".", commit, tree, _changes(top))


def _changes(top: Path) -> list[str]:
    """Paths that differ from HEAD, also where a setting or a flag tells Git not to look."""
    status = git(top, "--no-optional-locks", "status", "--porcelain", "-z", "--no-renames", "--untracked-files=normal",
                 "--ignore-submodules=none")
    changes = {entry[3:] for entry in status.split("\0") if entry}
    for entry in filter(None, git(top, "ls-files", "-v", "-z").split("\0")):
        flag, path = entry[0], entry[2:]
        # "S" is skip-worktree: normal for a file that a sparse checkout leaves out. Small is assume-unchanged.
        if os.path.lexists(top / path) if flag in "Ss" else flag.islower():
            changes.add(f"{path} (hidden from git status)")
    return sorted(changes)


def _some(paths: list[str]) -> str:
    more = f" and {len(paths) - 5} more" if len(paths) > 5 else ""
    return ", ".join(_clean(path) for path in paths[:5]) + more


# Run

def _now() -> datetime:
    return datetime.now(timezone.utc)


def run(command: list[str], *, push: bool, remote: str | None, now: Callable[[], datetime]) -> int:
    """Run `command`, store a report about it and return its exit code, or 125 for a pass without a good report."""
    try:
        before, program, target = _ready(command[0], push, remote)
        recorded = recorded_command(command, before.top)
        _say(f"testing {before.commit[:12]}; recorded as: {_clean(' '.join(recorded), 300)}")
        started = now()
        exit_code, tests = _execute([program, *command[1:]], before.top)
        completed = now()
    except _ERRORS as error:
        _say(f"nothing ran: {_reason(error)}")
        return NOT_KEPT
    if tests is None and any(JUNIT in arg for arg in command):
        _say("the JUnit file was not written or cannot be read")
    try:
        report = LocalTestReport(
            schema_version="ci-esta/local-tests/v1", commit=before.commit, tree=before.tree, command=recorded,
            directory=before.directory, started_at=started, completed_at=completed, exit_code=exit_code,
            checkout_changed=_changed_since(before), tests=tests, system=f"{platform.system()} {platform.machine()}",
        )
        _say(f"{report.outcome}: {_result(report)}")
        path = report_branch.store(before.top, report.commit, f"{report.started_at:%Y%m%dT%H%M%SZ}",
                                   report.model_dump_json(indent=2) + "\n", f"{report.outcome}: {report.commit[:12]}")
        _say(f"stored as {path} on the branch {BRANCH}")
    except _ERRORS as error:
        _say(f"no report was stored: {_reason(error)}")
        return exit_code or NOT_KEPT
    kept = _send(before.top, target)
    _say(NOTICE)
    return exit_code or (0 if kept and report.outcome == "passed" else NOT_KEPT)


def _ready(name: str, push: bool, remote: str | None) -> tuple[_Checkout, str, str | None]:
    """The checkout, the program to start and the remote to push to. Raises when a run could not be reported."""
    checkout = _look()
    if checkout.changes:
        raise ValueError(f"the checkout is not clean; commit, stash or ignore: {_some(checkout.changes)}")
    program = shutil.which(name)
    if program is None:
        raise ValueError(f"command not found: {name}")
    target = report_branch.choose_remote(checkout.top, remote) if push else None
    if push and target is None:
        raise ValueError("there is no remote to push to")
    report_branch.require_usable(checkout.top)
    return checkout, program, target


def _execute(command: list[str], root: Path) -> tuple[int, JUnitCounts | None]:
    with TemporaryDirectory(prefix="ci-esta-", ignore_cleanup_errors=True) as folder:
        junit = Path(folder) / "junit.xml"
        process = subprocess.Popen([arg.replace(JUNIT, str(junit)) for arg in command])
        try:
            code = process.wait()
        except KeyboardInterrupt:
            process.wait()  # The command got it too. Let it clean up.
            raise
        counts = junit_counts(junit, lambda name: _without_secrets(name, root))
        return code if code >= 0 else 128 - code, counts


def _changed_since(before: _Checkout) -> bool:
    after = _look()
    if after.commit != before.commit:
        _say(f"the checkout changed during the run: HEAD is now {after.commit[:12]}")
    if after.changes:
        _say(f"the checkout changed during the run: {_some(after.changes)}; ignore such files or write them elsewhere")
    return after.commit != before.commit or bool(after.changes)


def _send(top: Path, remote: str | None) -> bool:
    if remote is None:
        _say("only in this clone; --push sends it")
        return True
    try:
        sent = report_branch.push(top, remote)
    except _ERRORS as error:
        _say(f"not pushed; the report is only in this clone until the next --push: {_reason(error)}")
        return False
    _say(f"pushed {sent} report{'' if sent == 1 else 's'} to {remote}{'' if sent else '; it was there already'}")
    return True


# Check

def check(commit: str, *, remote: str | None) -> int:
    """Say what the reports tell about the files of `commit`: 0 passed, 1 not passed, 3 no report, 2 could not tell."""
    try:
        top = _top()
        wanted, tree = _commit_and_tree(top, commit)
        source = report_branch.choose_remote(top, remote)
        files, reached = report_branch.read(top, tree, source)
        changes = _changes(top) if wanted == resolve(top, "HEAD^{commit}") else []
    except _ERRORS as error:
        _say(f"could not tell: {_reason(error)}")
        return 2
    # The order of two runs in the same second is not known, so the one that did not pass counts as the newer.
    runs = sorted(filter(None, (_counted(file, tree) for file in files)), reverse=True,
                  key=lambda run: (run[0].started_at, run[0].outcome != "passed"))
    if not reached:
        _say(f"{source} could not be read; " + ("newer reports may be missing" if runs else "could not tell"))
        if not runs:
            return 2
    # The newest run of every command decides: a small run that passes does not cover a full one that failed.
    newest: dict[tuple[str, ...], str] = {}
    for report, _ in runs:
        newest.setdefault((report.directory, *report.command), report.outcome)
    code = 3 if not runs else 0 if set(newest.values()) == {"passed"} else 1
    lines = [f"{_VERDICTS[code]}: {wanted[:12]}"]
    for report, on_remote in runs:
        lines += _described(report, wanted, f"on {source}" if on_remote else "only in this clone")
    lines += [f"not counted: {_clean(file.path)}: does not read as a report written by this command"
              for file in files if _counted(file, tree) is None]
    if changes:
        lines.append(f"No report covers the changes here that are not committed: {_some(changes)}")
    lines += ["Whether these commands run every test is not known.", NOTICE] if runs else [
        "Make one: ci-esta local-tests run -- COMMAND"]
    encoding = sys.stdout.encoding or "utf-8"
    print("\n".join(lines).encode(encoding, "replace").decode(encoding))
    return code


def _counted(file: StoredFile, tree: str) -> tuple[LocalTestReport, bool] | None:
    try:
        report = LocalTestReport.model_validate_json(file.content)
    except (ValueError, OverflowError):  # Overflow: a time that UTC cannot express.
        return None
    good = report.tree == tree and report.commit == file.path.split("/")[1]
    return (report, file.on_remote) if good else None


def _described(report: LocalTestReport, commit: str, where: str) -> list[str]:
    place = "" if report.directory == "." else f" (in {_clean(report.directory)})"
    changed = "; the checkout changed during the run" if report.checkout_changed else ""
    subject = "this commit" if report.commit == commit else f"{report.commit[:12]}, which has the same files"
    names = report.tests.failed_names if report.tests else []
    return [
        f"- {report.outcome}: {_clean(' '.join(report.command), 300)}{place}",
        f"  {_clean(_result(report))}{changed}",
        *(f"  failed: {_clean(name)}" for name in names),
        f"  {report.started_at:%Y-%m-%d %H:%M:%S} UTC, "
        f"{format_duration(elapsed_seconds(report.started_at, report.completed_at))}, {_clean(report.system)}; "
        f"for {subject}; {where}",
    ]


def _result(report: LocalTestReport) -> str:
    tests = report.tests
    counts = "how many tests ran is not known" if tests is None else (
        f"{tests.total} tests: {tests.passed} passed, {tests.failed} failed, {tests.skipped} skipped")
    return f"exit code {report.exit_code}; {counts}"


def main(argv: list[str] | None = None, *, now: Callable[[], datetime] = _now) -> int:
    argv = sys.argv[1:] if argv is None else argv
    # argparse treats `--` differently between Python versions, so the command is split off first.
    cut = argv.index("--") if "--" in argv else len(argv)
    options, command = argv[:cut], argv[cut + 1:]
    parser = argparse.ArgumentParser(prog="ci-esta local-tests", description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    runner = actions.add_parser("run", usage="%(prog)s [-h] [--push] [--remote NAME] -- COMMAND...",
                                help="Run COMMAND on a clean checkout and keep a report about it")
    runner.add_argument("--push", action="store_true",
                        help=f"Send the branch {BRANCH} to the remote, with earlier reports of this clone")
    checker = actions.add_parser("check", help="Say whether a commit has a report and whether it passed")
    checker.add_argument("commit", nargs="?", default="HEAD", metavar="COMMIT")
    for action in (runner, checker):
        action.add_argument("--remote", metavar="NAME", help="The remote's name (default: origin, or the only one)")
    args = parser.parse_args(options)
    if args.action == "run" and not command:
        runner.error("give the test command after --")
    if args.action == "check" and cut < len(argv):
        checker.error("check takes no command")
    try:
        if args.action == "run":
            return run(command, push=args.push, remote=args.remote, now=now)
        return check(args.commit, remote=args.remote)
    except KeyboardInterrupt:
        _say("interrupted")
        return INTERRUPTED
