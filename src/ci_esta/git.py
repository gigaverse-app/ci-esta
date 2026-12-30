"""The one way CI-esta reads Git."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path


def tracked_files(repo: Path, *pathspec: str) -> list[str]:
    """Git's tracked path inventory, preserving spaces and non-ASCII names."""
    return [path for path in git(repo, "ls-files", "-z", "--", *pathspec).split("\0") if path]


def git(repo: Path, *args: str, stdin: str | None = None, offline: bool = False) -> str:
    """Run Git in `repo` and return its output as text; a failure raises `CalledProcessError`.

    `stdin` is Git's standard input. With `offline`, Git cannot use the network: in a partial clone it would
    otherwise download a missing object that a command asks for.

    Output is decoded as UTF-8, which is what Git writes for paths with `-z` and for blobs in
    this repository's languages, not with the locale's encoding, which differs on Windows.
    """
    # dry-lint: distinct-from actions/resolve-lane-evidence/release_version.py::git
    # That copy is a standalone script an action runs without CI-esta installed, so it cannot import this.
    network = {"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""} if offline else {}
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        input=stdin,
        # The pathspecs CI-esta passes are patterns such as `*.py`. With GIT_LITERAL_PATHSPECS=1 in the caller's
        # environment Git would look for a file of that exact name and report an empty inventory.
        env={**os.environ, "GIT_LITERAL_PATHSPECS": "0", **network},
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="surrogateescape",
    ).stdout
