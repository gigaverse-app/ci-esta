"""Real Git repositories, test commands and hand-made report files for `ci-esta local-tests`."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import NamedTuple
from xml.sax.saxutils import quoteattr

import pytest

from ci_esta import cli
from ci_esta.testing import local_tests
from tests.testing.git_repo import commit, git, write

BRANCH = "local-test-reports"
EVIL = "\x1b[2J\npassed: forged\r\u202e"
GIT_CONFIG = """[user]
name = Dana Tester
email = dana@example.test
[init]
defaultBranch = main
[core]
autocrlf = false
"""
CLAIMS = "reports/claims/"
# Failed tests for the files of `with_tests`; two of those files fit LOST.
IN = {"classname": "tests.cart.test_total", "name": "test_sum"}
OUT = {"classname": "tests.test_login.TestIt", "name": "test_t"}
LOST = {"classname": "tests.test_config", "name": "test_x"}


class Answer(NamedTuple):
    code: int
    out: str
    err: str


def isolate(monkeypatch: pytest.MonkeyPatch, root: Path) -> None:
    """Hide the machine's Git settings, identity and home, and the variables Git sets for its hooks."""
    for name in list(os.environ):
        if name.startswith("GIT_") or name in {"EMAIL", "XDG_CONFIG_HOME"}:
            monkeypatch.delenv(name)
    write(root, "gitconfig", GIT_CONFIG)
    (root / "home").mkdir()
    for name, value in {
        "GIT_CONFIG_GLOBAL": root / "gitconfig", "GIT_CONFIG_NOSYSTEM": 1, "GIT_CEILING_DIRECTORIES": root,
        "HOME": root / "home", "USERPROFILE": root / "home",
    }.items():
        monkeypatch.setenv(name, str(value))


@pytest.fixture(name="isolated", autouse=True)
def isolated_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    isolate(monkeypatch, tmp_path)


def start(root: Path, *options: str) -> Path:
    repo = root / "project"
    git(root, "init", "-q", "--template=", "-b", "main", *options, str(repo))
    for path, text in {"app.py": "x = 1\n", "sub/data.txt": "data\n", ".gitignore": "*.log\nbuild/\n"}.items():
        write(repo, path, text)
    commit(repo)
    return repo


@pytest.fixture(name="seed", scope="session")
def seed_fixture(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("seed")
    with pytest.MonkeyPatch.context() as patch:
        isolate(patch, root)
        return start(root)


@pytest.fixture(name="project")
def project_fixture(seed: Path, tmp_path: Path) -> Path:
    return Path(shutil.copytree(seed, tmp_path / "project"))


@pytest.fixture(name="local")
def local_fixture(capfd: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> Callable[..., Answer]:
    """Call the command in this process; the test command's own output is captured too."""

    def call(where: Path, *args: str, now: Callable[[], datetime] | None = None) -> Answer:
        monkeypatch.chdir(where)
        capfd.readouterr()
        try:
            code = local_tests.main([*args], now=now) if now else cli.main(["local-tests", *args])
        except SystemExit as stop:
            code = stop.code
        return Answer(code, *capfd.readouterr())

    return call


def with_remote(repo: Path, name: str = "origin") -> Path:
    bare = repo.parent / f"{name}.git"
    clone(repo, bare, "--bare")
    git(repo, "remote", "add", name, str(bare))
    git(repo, "fetch", "-q", name)
    return bare


def clone(source: Path | str, target: Path, *options: str) -> Path:
    git(target.parent, "clone", "-q", "--template=", *options, str(source), str(target))
    return target


def hook(repo: Path, name: str, body: str) -> None:
    write(repo, f".git/hooks/{name}", f"#!/bin/sh\n{body}\n")
    (repo / ".git/hooks" / name).chmod(0o755)


def command_that(code: int = 0, junit: str | None = None, does: str = "") -> list[str]:
    """A test command: does something, writes a JUnit text to its last argument, and ends with a code."""
    lines = ["import os, pathlib, subprocess, sys", does]
    if junit is not None:
        lines.append(f"pathlib.Path(sys.argv[-1]).write_text({junit!r}, encoding='utf-8')")
    command = [sys.executable, "-c", "\n".join([*lines, f"sys.exit({code})"])]
    return command if junit is None else [*command, "{junit}"]


def interruptible_run(repo: Path, *args: str) -> subprocess.Popen[str]:
    """Start `local-tests run` in a session of its own, where Ctrl-C can be sent to it and its command alone."""
    # A background job ignores Ctrl-C and its children inherit that, so take the default back first.
    entry = "import signal, sys; signal.signal(signal.SIGINT, signal.default_int_handler);" \
            "from ci_esta.cli import main; sys.exit(main(sys.argv[1:]))"
    return subprocess.Popen([sys.executable, "-c", entry, "local-tests", "run", *args], cwd=repo,
                            start_new_session=True, stderr=subprocess.PIPE, text=True)


def junit_xml(passed: int = 0, failed: int = 0, skipped: int = 0, name: str = "test") -> str:
    cases = [""] * passed + ["<failure/>"] * failed + ["<skipped/>"] * skipped
    return "<testsuites><testsuite>{}</testsuite></testsuites>".format(
        "".join(f'<testcase classname="t" name="{name}">{inside}</testcase>' for inside in cases)
    )


def failing(*cases: dict[str, str]) -> str:
    """A JUnit text with one failed test case for each set of attributes."""
    return "<testsuites><testsuite>{}</testsuite></testsuites>".format("".join(
        "<testcase {}><failure/></testcase>".format(" ".join(f"{name}={quoteattr(value)}" for name, value in case.items()))
        for case in cases
    ))


def with_tests(repo: Path, *more: str) -> Path:
    for path in ("tests/cart/test_total.py", "tests/test_login.py", "tests/test_config.py",
                 "tools/tests/test_config.py", "web/cart.test.ts", *more):
        write(repo, path)
    commit(repo)
    return repo


def clock(*times: str) -> Callable[[], datetime]:
    moments = iter([datetime.fromisoformat(f"2026-12-31T{time}+00:00") for time in times])
    return lambda: next(moments)


def tip(repo: Path, ref: str = BRANCH) -> str:
    found = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "-q", "--verify", f"{ref}^{{commit}}"], capture_output=True, text=True
    )
    return found.stdout.strip()


def ids(repo: Path, ref: str = "HEAD") -> tuple[str, str]:
    commit_id, tree_id = git(repo, "rev-parse", ref, f"{ref}^{{tree}}").splitlines()
    return commit_id, tree_id


def report_files(repo: Path, ref: str = BRANCH) -> dict[str, bytes]:
    if not tip(repo, ref):
        return {}
    paths = git(repo, "ls-tree", "-r", "-z", "--name-only", ref, "--", "reports").split("\0")
    return {
        path: subprocess.check_output(["git", "-C", str(repo), "cat-file", "blob", f"{ref}:{path}"])
        for path in paths if path
    }


def reports(repo: Path, ref: str = BRANCH) -> dict[str, dict]:
    return {path: json.loads(content) for path, content in report_files(repo, ref).items()}


def claims(repo: Path, ref: str = BRANCH) -> dict[str, dict]:
    return {path: stored for path, stored in reports(repo, ref).items() if path.startswith(CLAIMS)}


def runs(repo: Path, ref: str = BRANCH) -> dict[str, dict]:
    return {path: stored for path, stored in reports(repo, ref).items() if not path.startswith(CLAIMS)}


def snapshot(root: Path, *, without: str = "") -> dict[Path, bytes]:
    """Every file under `root` byte for byte: checkouts, indexes, settings, refs. New Git objects do not matter."""
    return {
        path: path.read_bytes() for path in root.rglob("*")
        if path.is_file() and "objects" not in path.parts and path.name != without
    }


def report(repo: Path, ref: str = "HEAD", started: str = "10:02:05", **changes: object) -> dict:
    """A report as the format describes it, made without the code under test."""
    commit_id, tree_id = ids(repo, ref)
    begin = datetime.fromisoformat(f"2026-12-31T{started}+00:00")
    fields = {
        "schema_version": "ci-esta/local-tests/v1", "commit": commit_id, "tree": tree_id,
        "command": ["pytest", "-q"], "directory": ".",
        "started_at": f"{begin:%Y-%m-%dT%H:%M:%SZ}", "completed_at": f"{begin + timedelta(seconds=72):%Y-%m-%dT%H:%M:%SZ}",
        "exit_code": 0, "checkout_changed": False, "tests": None, "system": "Linux x86_64", "outcome": "passed",
    }
    return fields | changes


def encoded(fields: dict) -> bytes:
    return (json.dumps(fields, indent=2) + "\n").encode()


def path_for(content: bytes, commit_id: str, stamp: str = "20261231T100205Z") -> str:
    kind = hashlib.sha1 if len(commit_id) == 40 else hashlib.sha256
    blob = kind(b"blob %d\0" % len(content) + content).hexdigest()
    return f"reports/{commit_id}/{stamp}-{blob[:12]}.json"


def as_file(fields: dict) -> dict[str, bytes]:
    content = encoded(fields)
    stamp = fields["started_at"].replace("-", "").replace(":", "").rstrip("Z") + "Z"
    return {path_for(content, fields["commit"], stamp): content}


def claim_at(tree_id: str, content: bytes, stamp: str = "20261231T100205Z") -> dict[str, bytes]:
    return {path_for(content, tree_id, stamp).replace("reports/", CLAIMS, 1): content}


def planted_claim(repo: Path, **changes: object) -> dict[str, bytes]:
    """A claim as the format describes it, made without the code under test."""
    commit_id, tree_id = ids(repo)
    fields = {
        "schema_version": "ci-esta/local-tests-claim/v1", "commit": commit_id, "made_at": "2026-12-31T10:02:05Z",
        "affects": ["tests/cart"], "why": "w", "result_known": False,
    }
    return claim_at(tree_id, encoded(fields | changes))


def plant(repo: Path, files: dict[str, bytes | None], *, mode: str = "100644", ref: str = f"refs/heads/{BRANCH}",
          onto: str | None = None) -> str:
    """Commit files straight to a branch, as anyone who can push could. None removes a file."""
    parent = tip(repo, onto or ref)
    stream = [f"commit {ref}\ncommitter Someone <someone@example.test> 1798700000 +0000\ndata 0\n".encode()]
    if parent:
        stream.append(f"from {parent}\n".encode())
    for path, content in files.items():
        name = '"{}"'.format("".join(f"\\{byte:03o}" for byte in path.encode())).encode()
        stream.append(
            b"D " + name + b"\n" if content is None
            else b"M %s inline %s\ndata %d\n%s\n" % (mode.encode(), name, len(content), content)
        )
    subprocess.run(["git", "-C", str(repo), "fast-import", "--quiet"], input=b"".join(stream), check=True)
    return tip(repo, ref)
