"""Stdlib-only repository-relative path normalization shared across native runners and dialects."""

from __future__ import annotations

import os
from pathlib import Path


def repository_path(path: str | Path, repo: Path) -> str:
    """Return the POSIX repository-relative form of `path` after resolving symlinks."""
    rel = os.path.relpath(os.path.realpath(path), os.path.realpath(repo)).replace("\\", "/")
    return "." if rel == "." else rel.removeprefix("./")


def in_repository_path(path: str | Path, repo: Path) -> str | None:
    """Return the POSIX repository-relative path of `path`, or `None` if outside `repo`."""
    rel = repository_path(path, repo)
    if rel == ".." or rel.startswith("../"):
        return None
    return rel
