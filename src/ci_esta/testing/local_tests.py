"""Run tests on this machine and keep a report for the tested commit on a branch of its own.

The reports are information for people. CI does not read them and skips nothing because of them.
"""

from __future__ import annotations

import argparse
import os
import platform
import posixpath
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

from ci_esta.git import git, tracked_files
from ci_esta.testing import report_branch
from ci_esta.testing.junit import JUnitCounts, TestFiles, junit_counts
from ci_esta.testing.report_branch import BRANCH, CLAIMS, StoredFile, resolve
from ci_esta.timing import elapsed_seconds, format_duration

NOT_KEPT = 125  # What `timeout`, `env` and `docker run` return for a failure of their own.
INTERRUPTED = 130
JUNIT = "{junit}"
NOTICE = "This is information for people, not proof. CI does not read it and skips nothing because of it."
CLAIM_NOTICE = ("A claim is what the author said. It changes no result, "
                "and a test outside it can fail for another reason than the change.")
MAX_WHY = 500

_ERRORS = (subprocess.CalledProcessError, OSError, ValueError)
_VERDICTS = {0: "passed", 1: "not passed", 3: "no report"}

UtcSecond = Annotated[AwareDatetime, AfterValidator(lambda time: time.astimezone(timezone.utc).replace(microsecond=0))]
ObjectId = Annotated[str, Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")]
Outcome = Literal["passed", "failed", "changed", "no-tests"]


class _Stored(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore", strict=True)


class Claim(_Stored):
    """Which tests a change can affect, as its author said before a run. The path on the branch names the tree.

    The tree is not in here, because earlier versions take every file that names it for a report.
    """

    schema_version: Literal["ci-esta/local-tests-claim/v1"]
    commit: ObjectId
    made_at: UtcSecond
    affects: list[str] | None  # `None`: the author is not sure. Empty: nothing.
    why: str
    result_known: bool


class LocalTestReport(_Stored):
    """What one run of one command did on one commit."""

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
    claims: list[str] = []  # Paths of the claims that were stored before the command started.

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


def run(command: list[str], *, push: bool, remote: str | None, now: Callable[[], datetime],
        affects: list[str] | None = None, why: str | None = None) -> int:
    """Run `command`, store a report about it and return its exit code, or 125 for a pass without a good report.

    With `why`, first store the claim that the change can affect the tests in `affects`; `None` says "not sure".
    """
    try:
        before, program, target = _ready(command[0], push, remote)
        files = [_utf8(file) for file in tracked_files(before.top)]
        if affects:
            affects = _in_repository(affects, before.directory, files)
        recorded = recorded_command(command, before.top)
        _say(f"testing {before.commit[:12]}; recorded as: {_clean(' '.join(recorded), 300)}")
        started = now()
        claims = _claims_before(before, affects, why, started)
        for number, (_, claim) in enumerate(claims, 1):
            _say(f"claim {number}: {'; '.join(_stated(claim))}")
        exit_code, tests = _execute([program, *command[1:]], before.top, TestFiles(files))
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
            claims=[file.path for file, _ in claims],
        )
        _say(f"{report.outcome}: {_result(report)}")
        for line in _compared(claims, report):
            _say(line)
        # Without the defaults, a report that has nothing to say about claims is the same as before there were any.
        _store(before.top, report.commit, report.started_at, report.model_dump_json(indent=2, exclude_defaults=True),
               f"{report.outcome}: {report.commit[:12]}")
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


def _in_repository(names: list[str], directory: str, files: list[str]) -> list[str]:
    """The paths from the top. Raises for one that the commit does not hold: every failure would be outside of it."""
    paths = set()
    for name in names:
        path = posixpath.normpath(posixpath.join(directory, _utf8(name).replace(os.sep, "/")))
        if not name or not (path == "." or path in files or any(file.startswith(f"{path}/") for file in files)):
            raise ValueError(f"'{name}' is not a file or folder of this commit; "
                             "give relative paths, no pattern and no single test")
        paths.add(path)
    return sorted(paths)


def _claims_before(before: _Checkout, affects: list[str] | None, why: str | None,
                   made_at: datetime) -> list[tuple[StoredFile, Claim]]:
    """Store the claim, if there is one, and return all for these files that this clone holds, the oldest first."""
    try:
        kept = _parsed(report_branch.read(before.top, before.tree, None, reports=why is not None)[0], before.tree)
    except subprocess.CalledProcessError as error:
        if why is not None:
            raise
        _say(f"earlier claims cannot be read here: {_reason(error)}")
        kept = {}
    if why is not None:
        claim = Claim(
            schema_version="ci-esta/local-tests-claim/v1", commit=before.commit, made_at=made_at, affects=affects,
            why=_without_secrets(why, before.top),
            result_known=any(isinstance(item, LocalTestReport) for item in kept.values()),
        )
        file = _store(before.top, f"claims/{before.tree}", claim.made_at, claim.model_dump_json(indent=2),
                      f"claim: {claim.commit[:12]}")
        kept[file] = claim
    return _claims(kept)


def _store(top: Path, folder: str, time: datetime, content: str, message: str) -> StoredFile:
    content += "\n"
    path = report_branch.store(top, folder, f"{time:%Y%m%dT%H%M%SZ}", content, message)
    _say(f"stored as {path} on the branch {BRANCH}")
    return StoredFile(path, content, on_remote=False)


def _execute(command: list[str], root: Path, files: TestFiles) -> tuple[int, JUnitCounts | None]:
    with TemporaryDirectory(prefix="ci-esta-", ignore_cleanup_errors=True) as folder:
        junit = Path(folder) / "junit.xml"
        process = subprocess.Popen([arg.replace(JUNIT, str(junit)) for arg in command])
        try:
            code = process.wait()
        except KeyboardInterrupt:
            process.wait()  # The command got it too. Let it clean up.
            raise
        counts = junit_counts(junit, lambda name: _without_secrets(name, root), files)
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
    claims = sum(path.startswith(CLAIMS) for path in sent)
    what = _number(len(sent) - claims, "report") + (f" and {_number(claims, 'claim')}" if claims else "")
    _say(f"pushed {what} to {remote}{'' if sent else '; it was there already'}")
    return True


def _number(count: int, name: str) -> str:
    return f"{count} {name}{'' if count == 1 else 's'}"


# Claims

def _claims(kept: dict[StoredFile, LocalTestReport | Claim | None]) -> list[tuple[StoredFile, Claim]]:
    return sorted(((file, item) for file, item in kept.items() if isinstance(item, Claim)),
                  key=lambda claim: (claim[1].made_at, claim[0].path))


def _stated(claim: Claim) -> list[str]:
    paths = _clean(", ".join(claim.affects), 300) if claim.affects else "nothing"
    held = "already held a" if claim.result_known else "held no"
    return ["not sure what is affected" if claim.affects is None else f"can affect {paths}",
            f"why: {_clean(claim.why, MAX_WHY)}", f"made when its clone {held} result for these files"]


def _compared(claims: list[tuple[StoredFile, Claim]], report: LocalTestReport) -> list[str]:
    """What this run says about each claim. A claim that the report does not list may have been made after it."""
    lines, unlisted = [], []
    for number, (file, claim) in enumerate(claims, 1):
        if file.path in report.claims:
            lines.append(f"claim {number}: {_comparison(claim, report)}")
        else:
            unlisted.append(str(number))
    if unlisted:
        lines.append(f"claim {', '.join(unlisted)}: not compared; nothing shows that it was saved before this run")
    return lines


def _comparison(claim: Claim, report: LocalTestReport) -> str:
    tests = report.tests
    if tests is None or not tests.failed:
        return ("not compared; which tests failed is not known" if report.exit_code
                else "not put to the test; no failed test is known")
    if claim.affects is None:
        return "not compared; the author was not sure"
    inside, outside = [], []
    for file in tests.failed_files:
        held = any(path in (".", file) or file.startswith(f"{path}/") for path in claim.affects)
        (inside if held else outside).append(file)
    parts = []
    for files, where in ((inside, "inside"), (outside, "outside")):
        count = sum(tests.failed_files[file] for file in files)
        parts.append(f"{count} {where}" + (f" ({_some(files)})" if files else ""))
    unplaced = tests.failed - sum(tests.failed_files.values())
    return f"of the failed tests {', '.join(parts)}, {unplaced} can't be placed"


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
    kept = _parsed(files, tree)
    claims = _claims(kept)
    # The order of two runs in the same second is not known, so the one that did not pass counts as the newer.
    runs = sorted(((file, item) for file, item in kept.items() if isinstance(item, LocalTestReport)), reverse=True,
                  key=lambda run: (run[1].started_at, run[1].outcome != "passed"))
    if not reached:
        _say(f"{source} could not be read; " + ("newer reports may be missing" if runs else "could not tell"))
        if not runs:
            return 2
    # The newest run of every command decides: a small run that passes does not cover a full one that failed.
    newest: dict[tuple[str, ...], str] = {}
    for _, report in runs:
        newest.setdefault((report.directory, *report.command), report.outcome)
    code = 3 if not runs else 0 if set(newest.values()) == {"passed"} else 1
    lines = [f"{_VERDICTS[code]}: {wanted[:12]}"]
    for number, (file, claim) in enumerate(claims, 1):
        said, *more = _stated(claim)
        lines += [f"claim {number}: {said}", *(f"  {line}" for line in more),
                  f"  {claim.made_at:%Y-%m-%d %H:%M:%S} UTC; {_origin(file, claim, wanted, source)}"]
    for file, report in runs:
        lines += _described(report, _compared(claims, report), _origin(file, report, wanted, source))
    lines += [f"not counted: {_clean(file.path)}: does not read as a "
              f"{'claim' if file.path.startswith(CLAIMS) else 'report'} written by this command"
              for file, item in kept.items() if item is None]
    if changes:
        lines.append(f"No report covers the changes here that are not committed: {_some(changes)}")
    if claims:
        lines.append(CLAIM_NOTICE)
    lines += ["Whether these commands run every test is not known.", NOTICE] if runs else [
        "Make one: ci-esta local-tests run -- COMMAND"]
    encoding = sys.stdout.encoding or "utf-8"
    print("\n".join(lines).encode(encoding, "replace").decode(encoding))
    return code


def _parsed(files: list[StoredFile], tree: str) -> dict[StoredFile, LocalTestReport | Claim | None]:
    """What each file holds; `None` for one that this command did not write like this."""
    return {file: _counted(file, tree) for file in files}


def _counted(file: StoredFile, tree: str) -> LocalTestReport | Claim | None:
    try:
        if file.path.startswith(CLAIMS):
            return Claim.model_validate_json(file.content)
        report = LocalTestReport.model_validate_json(file.content)
    except (ValueError, OverflowError):  # Overflow: a time that UTC cannot express.
        return None
    return report if report.tree == tree and report.commit == file.path.split("/")[1] else None


def _origin(file: StoredFile, item: LocalTestReport | Claim, commit: str, source: str | None) -> str:
    subject = "this commit" if item.commit == commit else f"{item.commit[:12]}, which has the same files"
    return f"for {subject}; {f'on {source}' if file.on_remote else 'only in this clone'}"


def _described(report: LocalTestReport, compared: list[str], origin: str) -> list[str]:
    place = "" if report.directory == "." else f" (in {_clean(report.directory)})"
    changed = "; the checkout changed during the run" if report.checkout_changed else ""
    names = report.tests.failed_names if report.tests else []
    return [
        f"- {report.outcome}: {_clean(' '.join(report.command), 300)}{place}",
        f"  {_clean(_result(report))}{changed}",
        *(f"  failed: {_clean(name)}" for name in names),
        *(f"  {line}" for line in compared),
        f"  {report.started_at:%Y-%m-%d %H:%M:%S} UTC, "
        f"{format_duration(elapsed_seconds(report.started_at, report.completed_at))}, {_clean(report.system)}; {origin}",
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
    runner = actions.add_parser("run", usage="%(prog)s [-h] [--push] [--remote NAME] [(--affects PATH... | "
                                "--affects-nothing | --not-sure) --why TEXT] -- COMMAND...",
                                help="Run COMMAND on a clean checkout and keep a report about it")
    runner.add_argument("--push", action="store_true",
                        help=f"Send the branch {BRANCH} to the remote, with earlier reports of this clone")
    claim = runner.add_mutually_exclusive_group()
    claim.add_argument("--affects", metavar="PATH", nargs="+", action="extend",
                       help="Say before the tests which test files or folders the change can affect; skips nothing")
    claim.add_argument("--affects-nothing", dest="affects", action="store_const", const=[],
                       help="Say that the change can affect no test")
    claim.add_argument("--not-sure", action="store_true", help="Say that you do not know what it can affect")
    runner.add_argument("--why", metavar="TEXT", type=lambda text: " ".join(text.split()),
                        help=f"The reason, in at most {MAX_WHY} characters")
    checker = actions.add_parser("check", help="Say whether a commit has a report and whether it passed")
    checker.add_argument("commit", nargs="?", default="HEAD", metavar="COMMIT")
    for action in (runner, checker):
        action.add_argument("--remote", metavar="NAME", help="The remote's name (default: origin, or the only one)")
    args = parser.parse_args(options)
    if args.action == "run" and not command:
        runner.error("give the test command after --")
    if args.action == "run" and (args.not_sure or args.affects is not None) != (args.why is not None):
        runner.error("--why goes with one of --affects, --affects-nothing and --not-sure, and each of them needs it")
    if args.action == "run" and args.why is not None and not 0 < len(args.why) <= MAX_WHY:
        runner.error(f"give a reason of at most {MAX_WHY} characters after --why")
    if args.action == "check" and cut < len(argv):
        checker.error("check takes no command")
    try:
        if args.action == "run":
            return run(command, push=args.push, remote=args.remote, now=now, affects=args.affects, why=args.why)
        return check(args.commit, remote=args.remote)
    except KeyboardInterrupt:
        _say("interrupted")
        return INTERRUPTED
