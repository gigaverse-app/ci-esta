"""The one way CI-esta reads Git."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Change:
    """One committed path change between two Git revisions."""

    status: str
    path: str


def tracked_files(repo: Path, *pathspec: str) -> list[str]:
    """Git's tracked path inventory, preserving spaces and non-ASCII names."""
    return [path for path in git(repo, "ls-files", "-z", "--", *pathspec, raw=True).split("\0") if path]


def committed_changes(repo: Path, base: str, head: str) -> list[Change]:
    """Committed path changes between ``base`` and ``head``, preserving spaces, non-ASCII names, and submodules."""
    # Enforcement point: `-z` disables Git's core.quotePath escaping, `raw=True` preserves literal
    # path bytes without CR->LF rewriting, and `--ignore-submodules=none --no-relative` prevents
    # repo/user Git config from hiding submodule bumps or changes outside a subdirectory `repo`.
    entries = git(
        repo,
        "diff",
        "--name-status",
        "--no-renames",
        "--ignore-submodules=none",
        "--no-relative",
        "-z",
        base,
        head,
        "--",
        raw=True,
    ).split("\0")
    return [Change(status=status, path=path) for status, path in zip(entries[0:-1:2], entries[1:-1:2], strict=True)]


def require_committed_tree(repo: Path) -> None:
    """Reject uncommitted tracked edits and untracked non-ignored files anywhere in the repository."""
    # Enforcement point: resolve the repository top-level so subdirectory callers cannot miss
    # untracked files elsewhere in the checkout, and ignore repo submodule-ignore config.
    root = Path(git(repo, "rev-parse", "--show-toplevel").strip())
    if git(root, "status", "--porcelain", "-z", "--untracked-files=no", "--ignore-submodules=none", raw=True):
        raise ValueError("Tracked worktree differs from the planned commit")
    if git(root, "ls-files", "-z", "--others", "--exclude-standard", raw=True):
        raise ValueError("Untracked inputs are outside the committed selection contract")


def _git_env(*, offline: bool = False, env: Mapping[str, str] | None = None) -> dict[str, str]:
    network = {"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""} if offline else {}
    # The pathspecs CI-esta passes are patterns such as `*.py`. With GIT_LITERAL_PATHSPECS=1 in the caller's
    # environment Git would look for a file of that exact name and report an empty inventory.
    return {**os.environ, "GIT_LITERAL_PATHSPECS": "0", **(env or {}), **network}


def git(
    repo: Path,
    *args: str,
    stdin: str | None = None,
    offline: bool = False,
    env: Mapping[str, str] | None = None,
    raw: bool = False,
) -> str:
    """Run Git in `repo` and return its output as text; a failure raises `CalledProcessError`.

    `stdin` is Git's standard input. With `offline`, Git cannot use the network: in a partial clone it would
    otherwise download a missing object that a command asks for. `env` is added to this process's environment.
    With `raw`, stdout preserves CR/CRLF bytes verbatim (required for `-z` NUL-delimited path output).

    Output is decoded as UTF-8, which is what Git writes for paths with `-z` and for blobs in
    this repository's languages, not with the locale's encoding, which differs on Windows.
    """
    # dry-lint: distinct-from actions/resolve-lane-evidence/release_version.py::git
    # That copy is a standalone script an action runs without CI-esta installed, so it cannot import this.
    done = subprocess.run(
        ["git", "-C", str(repo), *args],
        # Bytes, because text mode ends lines with CRLF on Windows, which `git diff-tree --stdin` cannot read.
        input=None if stdin is None else stdin.encode("utf-8", "surrogateescape"),
        env=_git_env(offline=offline, env=env),
        capture_output=True,
    )
    done.stdout = done.stdout.decode("utf-8", "surrogateescape") if raw else _text(done.stdout)
    done.stderr = _text(done.stderr)
    done.check_returncode()
    return done.stdout


def read_files_at_revision(
    repo: Path,
    revision: str,
    paths: Iterable[str],
    *,
    offline: bool = False,
) -> dict[str, str | None]:
    """Read tracked file texts at ``revision`` in one ``git cat-file --batch`` process.

    Missing paths and non-blob objects (trees, commits/submodules) map to ``None``.
    Decoding matches :func:`git` (UTF-8 with ``surrogateescape`` and normalized newlines).
    """
    unique = list(dict.fromkeys(paths))
    if not unique:
        return {}
    results: dict[str, str | None] = {}
    if "\n" in revision or "\r" in revision:
        batch_paths: list[str] = []
        fallback_paths = unique
    else:
        batch_paths = [path for path in unique if "\n" not in path and "\r" not in path]
        fallback_paths = [path for path in unique if "\n" in path or "\r" in path]
    if batch_paths:
        payload = "".join(f"{revision}:{path}\n" for path in batch_paths).encode("utf-8", "surrogateescape")
        done = subprocess.run(
            ["git", "-C", str(repo), "cat-file", "--batch"],
            input=payload,
            env=_git_env(offline=offline),
            capture_output=True,
        )
        if done.returncode != 0:
            raise subprocess.CalledProcessError(
                done.returncode, done.args, output=_text(done.stdout), stderr=_text(done.stderr)
            )
        out = done.stdout
        pos = 0
        out_len = len(out)
        for path in batch_paths:
            nl = out.find(b"\n", pos)
            if nl < 0:
                raise subprocess.CalledProcessError(
                    128, done.args, output="", stderr=f"truncated git cat-file --batch header for {revision}:{path}"
                )
            header = out[pos:nl]
            pos = nl + 1
            parts = header.split(b" ")
            if (
                len(parts) == 3
                and len(parts[0]) in {40, 64}
                and parts[1] in {b"blob", b"tree", b"commit", b"tag"}
                and parts[2].isdigit()
            ):
                size = int(parts[2])
                end = pos + size
                if end > out_len:
                    raise subprocess.CalledProcessError(
                        128, done.args, output="", stderr=f"truncated git cat-file --batch body for {revision}:{path}"
                    )
                results[path] = _text(out[pos:end]) if parts[1] == b"blob" else None
                pos = end + 1 if end < out_len and out[end : end + 1] == b"\n" else end
            else:
                results[path] = None
    for path in fallback_paths:
        try:
            results[path] = git(repo, "cat-file", "blob", f"{revision}:{path}", offline=offline)
        except subprocess.CalledProcessError:
            results[path] = None
    return results


def _text(output: bytes) -> str:
    """Git's output as text mode reads it: CRLF and a lone CR become a newline."""
    return output.decode("utf-8", "surrogateescape").replace("\r\n", "\n").replace("\r", "\n")
