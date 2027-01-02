"""Runner protocol, glob matching, declaration closure, and error formatting for native selectors."""

from __future__ import annotations

import os
import re
import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from selective_deps import file_of, is_declaration

from ci_esta.resources import load_per_lane_inputs

#: A line of runner output that says why the graph failed, rather than a warning before it.
FAILURE = re.compile(r"\berror\b|could not|cannot|panic", re.IGNORECASE)


@dataclass(frozen=True)
class InputGraph:
    """Transitive repository-relative inputs for every requested test unit and setup entry.

    Invariants enforced by `finalize_graph`:
    - Every test unit requested by the caller is present as a key in `inputs`.
    - Each `inputs[test]` set includes the test file itself (or its owning tracked path).
    - Portable `.gv-dependency.yaml` declarations are transitively closed onto `inputs` and `setup`.
    """

    inputs: Mapping[str, set[str]]
    setup: Mapping[str, set[str]]
    source: str
    #: Optional per-graph ignore predicate (e.g. precision-scoped in Cargo) overriding runner.can_ignore.
    can_ignore: Callable[[str, set[str]], bool] | None = None


class NativeRunner(Protocol):
    """Contract implemented by language-specific native test runners (Bun, Cargo, ...).

    Every test unit is a repository-relative tracked file path (e.g. a Bun test file or a Cargo
    target root file such as `crates/a/src/lib.rs` or `crates/a/tests/integration.rs`).
    """

    @property
    def name(self) -> str:
        """Short lowercase runner identifier used in rule names (e.g. 'bun', 'cargo')."""
        ...

    @property
    def display_name(self) -> str:
        """Human-readable runner name for selection and lane reasons (e.g. 'Bun', 'Cargo')."""
        ...

    @property
    def environment(self) -> tuple[str, ...]:
        """Environment file names or path patterns whose edits require running every runner test."""
        ...

    @property
    def graph_kind(self) -> str:
        """Short noun phrase describing the dependency graph in fallback reasons."""
        ...

    @property
    def setup_label(self) -> str:
        """Noun phrase describing setup/preload inputs in selection and lane reasons."""
        ...

    @property
    def dependency_verb(self) -> str:
        """Verb connecting a test or setup unit to its hit inputs in lane reasons."""
        ...

    def tests(self, repo: Path, files: set[str]) -> list[str]:
        """Return the subset of `files` that are test units owned by this runner.

        Must be a pure filter over `files` (do not read the working tree independently), because
        lane admission also invokes `tests` on deleted paths to detect removed test files.
        """
        ...

    def graph(
        self,
        repo: Path,
        tests: list[str],
        files: set[str],
        declarations: Mapping[str, set[str]],
    ) -> InputGraph:
        """Build transitive repository inputs for every test in `tests` plus any runner setup units.

        `declarations` is the pre-validated mapping from `declared_edges(repo, files)`.
        Every entry in `tests` must appear in the returned `InputGraph.inputs` and include itself.
        """
        ...

    def can_ignore(self, path: str, files: set[str]) -> bool:
        """Whether an unmodeled changed `path` is known to have no untracked effect on this runner."""
        ...


def repository_path(path: str | Path, repo: Path) -> str:
    """Return the POSIX repository-relative form of `path` after resolving symlinks."""
    rel = os.path.relpath(os.path.realpath(path), os.path.realpath(repo)).replace("\\", "/")
    return "." if rel == "." else rel.removeprefix("./")


def resolve_executable(repo: Path, executable: str) -> str:
    """Resolve `executable` on PATH or, for path-like values, relative to `repo` as an absolute path.

    Preserves `.absolute()` (rather than `.resolve()`) so symlinked shims keep their `argv[0]` name.
    """
    if os.sep in executable or "/" in executable or (os.altsep and os.altsep in executable):
        candidate = Path(executable)
        target = candidate if candidate.is_absolute() else repo / candidate
        resolved = shutil.which(str(target))
        if resolved is not None:
            return str(Path(resolved).absolute())
    resolved = shutil.which(executable)
    if resolved is None:
        raise FileNotFoundError(f"{executable} is not installed")
    return resolved


def environment_patterns(names: Sequence[str]) -> list[str]:
    """Expand environment file names/relative paths to root-or-nested glob patterns."""
    return [
        pattern
        for name in names
        for pattern in ((name,) if "**" in name else (name, f"**/{name}"))
    ]


def matches_environment(path: str, patterns: Sequence[str]) -> bool:
    """Whether `path` matches any environment file or glob pattern via the canonical matcher."""
    matcher = load_per_lane_inputs().pattern_matches
    return any(matcher(path, pattern) for pattern in patterns)


def _close_declarations(deps: set[str], declarations: Mapping[str, set[str]]) -> set[str]:
    closed = {file_of(node) for node in deps}
    visited = set(closed)
    pending = list(closed)
    while pending:
        current = pending.pop()
        for target in declarations.get(current, ()):
            path = file_of(target)
            closed.add(path)
            # Only `kind: import` targets (unprefixed) recurse; `@contents:` content leaves stop here.
            if path == target and path not in visited:
                visited.add(path)
                pending.append(path)
    return closed


def finalize_graph(
    tests: Sequence[str],
    graph: InputGraph,
    declarations: Mapping[str, set[str]],
) -> InputGraph:
    """Enforce complete graph coverage for `tests` and apply portable dependency declarations.

    Invariant: a runner that omits a requested test from `graph.inputs` raises `ValueError`
    (forcing a conservative full fallback); each present entry is closed over itself and `declarations`.
    """
    missing = sorted(set(tests) - set(graph.inputs))
    if missing:
        raise ValueError(f"Runner graph reported no inputs for {', '.join(missing)}")
    closed_inputs = {
        test: _close_declarations(set(graph.inputs[test]) | {test}, declarations)
        for test in tests
    }
    closed_setup = {
        unit: _close_declarations(set(deps) | {unit}, declarations)
        for unit, deps in graph.setup.items()
    }
    return InputGraph(inputs=closed_inputs, setup=closed_setup, source=graph.source, can_ignore=graph.can_ignore)


def unexplained_inputs(
    changed: set[str],
    graph: InputGraph,
    files: set[str],
    can_ignore: Callable[[str, set[str]], bool],
) -> list[str]:
    """Changed inputs not modeled by `graph`, exempting declaration files and runner-ignored paths."""
    ignore = graph.can_ignore if graph.can_ignore is not None else can_ignore
    modeled = (
        set().union(*graph.inputs.values(), *graph.setup.values())
        if (graph.inputs or graph.setup)
        else set()
    )
    return sorted(
        path
        for path in changed - modeled
        if not is_declaration(path) and not ignore(path, files)
    )


def failure(error: Exception) -> str:
    """Why a runner graph failed: the first stderr line that reads as an error, else its last lines.

    Tools print warnings (such as Bun's tsconfig `moduleSuffixes` notice) before the actual error,
    so the first line alone can hide the real failure. Handles `bytes` stderr and empty messages.
    """
    raw_stderr = getattr(error, "stderr", None)
    if isinstance(raw_stderr, (bytes, bytearray)):
        text = raw_stderr.decode("utf-8", errors="replace")
    elif isinstance(raw_stderr, str):
        text = raw_stderr
    else:
        text = ""
    text = text.strip() or str(error).strip()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    found = next((line for line in lines if FAILURE.search(line)), None)
    return found or " | ".join(lines[-3:]) or repr(error)
