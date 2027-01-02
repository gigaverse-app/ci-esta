"""The one way CI-esta reads Git."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Change:
    """One committed path change between two Git revisions."""

    status: str
    path: str


def tracked_files(repo: Path, *pathspec: str) -> list[str]:
    """Git's tracked path inventory, preserving spaces and non-ASCII names."""
    return [path for path in git(repo, "ls-files", "-z", "--", *pathspec).split("\0") if path]


def committed_changes(repo: Path, base: str, head: str) -> list[Change]:
    """Committed path changes between ``base`` and ``head``, preserving spaces and non-ASCII names."""
    # Enforcement point: `-z` disables Git's core.quotePath escaping so non-ASCII and space-bearing
    # filenames never come back wrapped in octal quotes.
    raw = git(repo, "diff", "--name-status", "--no-renames", "-z", base, head, "--")
    if not raw:
        return []
    entries = raw.split("\0")
    return [Change(status=status, path=path) for status, path in zip(entries[0:-1:2], entries[1:-1:2], strict=True)]


def require_committed_tree(repo: Path) -> None:
    """Reject uncommitted tracked edits and untracked non-ignored files in ``repo``."""
    # Enforcement point: committed-tree selection must reject any local modification or untracked
    # file that is absent from the planned commit.
    if git(repo, "status", "--porcelain", "-z", "--untracked-files=no"):
        raise ValueError("Tracked worktree differs from the planned commit")
    if git(repo, "ls-files", "-z", "--others", "--exclude-standard"):
        raise ValueError("Untracked inputs are outside the committed selection contract")


def git(
    repo: Path,
    *args: str,
    stdin: str | None = None,
    offline: bool = False,
    env: Mapping[str, str] | None = None,
) -> str:
    """Run Git in `repo` and return its output as text; a failure raises `CalledProcessError`.

    `stdin` is Git's standard input. With `offline`, Git cannot use the network: in a partial clone it would
    otherwise download a missing object that a command asks for. `env` is added to this process's environment.

    Output is decoded as UTF-8, which is what Git writes for paths with `-z` and for blobs in
    this repository's languages, not with the locale's encoding, which differs on Windows.
    """
    # dry-lint: distinct-from actions/resolve-lane-evidence/release_version.py::git
    # That copy is a standalone script an action runs without CI-esta installed, so it cannot import this.
    network = {"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""} if offline else {}
    done = subprocess.run(
        ["git", "-C", str(repo), *args],
        # Bytes, because text mode ends lines with CRLF on Windows, which `git diff-tree --stdin` cannot read.
        input=None if stdin is None else stdin.encode("utf-8", "surrogateescape"),
        # The pathspecs CI-esta passes are patterns such as `*.py`. With GIT_LITERAL_PATHSPECS=1 in the caller's
        # environment Git would look for a file of that exact name and report an empty inventory.
        env={**os.environ, "GIT_LITERAL_PATHSPECS": "0", **(env or {}), **network},
        capture_output=True,
    )
    done.stdout, done.stderr = _text(done.stdout), _text(done.stderr)
    done.check_returncode()
    return done.stdout


def _text(output: bytes) -> str:
    """Git's output as text mode reads it: CRLF and a lone CR become a newline."""
    return output.decode("utf-8", "surrogateescape").replace("\r\n", "\n").replace("\r", "\n")
