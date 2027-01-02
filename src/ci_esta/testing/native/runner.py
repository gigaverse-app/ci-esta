"""Runner protocol and dependency-graph primitives for native test selectors."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Protocol

#: A line of runner output that says why the graph failed, rather than a warning before it.
FAILURE = re.compile(r"\berror\b|could not|cannot|panic", re.IGNORECASE)


@dataclass(frozen=True)
class InputGraph:
    inputs: Mapping[str, set[str]]  # test unit -> transitive repository inputs
    setup: Mapping[str, set[str]]  # Bun preloads; empty for Cargo
    source: str  # named in the selection reason


class NativeRunner(Protocol):
    name: str  # "bun" | "cargo"
    environment: tuple[str, ...]

    def tests(self, repo: Path, files: set[str]) -> list[str]: ...
    def graph(self, repo: Path, tests: list[str], files: set[str]) -> InputGraph: ...
    def unexplained(self, changed: set[str], graph: InputGraph, files: set[str]) -> list[str]: ...


def environment_patterns(names: Sequence[str]) -> list[str]:
    """Expand environment file names/relative paths to root-or-nested glob patterns."""
    return [
        pattern
        for name in names
        for pattern in ((name,) if "**" in name else (name, f"**/{name}"))
    ]


def matches_environment(path: str, patterns: Sequence[str]) -> bool:
    """Whether `path` matches any runner environment file name or path pattern."""
    basename = Path(path).name
    for pattern in patterns:
        if "/" in pattern:
            if fnmatchcase(path, pattern):
                return True
            if pattern.startswith("**/") and fnmatchcase(path, pattern.removeprefix("**/")):
                return True
            if not pattern.startswith("**/") and path.endswith(f"/{pattern}"):
                return True
        elif fnmatchcase(basename, pattern):
            return True
    return False


def failure(error: Exception) -> str:
    """Why a runner graph failed: the first stderr line that reads as an error, else its last lines.

    Tools print warnings (such as Bun's tsconfig `moduleSuffixes` notice) before the actual error,
    so the first line alone can hide the real failure.
    """
    lines = [line.strip() for line in (getattr(error, "stderr", "") or str(error)).splitlines() if line.strip()]
    found = next((line for line in lines if FAILURE.search(line)), None)
    return found or " | ".join(lines[-3:]) or repr(error)
