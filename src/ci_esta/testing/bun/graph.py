"""Bun's module graph at planning time, for whole-lane selection.

Bun's bundler metafile lists every file each test bundles: its imports, followed transitively,
including text, JSON, style and asset imports. A changed file selects the lanes of the tests that
bundle it, so a README no test imports selects nothing, with no documentation rule. The executor narrows files using these same import and declaration edges.

A test preload declared in a `bunfig*.toml` runs before every test without being imported, so a change
to it, or to anything it bundles, reaches every Bun lane. Bun's environment files (`package.json`,
lockfiles, `bunfig*.toml`, `tsconfig*.json`) reach every Bun lane until a lockfile differ maps them to
packages. A graph Bun cannot build runs every Bun lane.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import tomllib
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from selective_deps import DependencyDeclarationError, crowded_sidecars, file_of, is_declaration

if TYPE_CHECKING:
    from pytest_selective.ci import Lane

from ci_esta.git import tracked_files
from ci_esta.testing.bun.discovery import test_files
from ci_esta.testing.bun.models import BUN_ENVIRONMENT_FILES, DeclarationAudit
from ci_esta.testing.bun.readers import names_untracked_inputs
from ci_esta.testing.dependencies import declared_edges

BUNFIG = re.compile(r"(?:^|/)bunfig[^/]*\.toml$")
#: Files Bun parses for further imports; other inputs (styles, images, text) are leaves.
MODULE = re.compile(r"\.(?:[cm]?[jt]sx?|json)$")
# Python CI test modules have their own runner. Keep helpers, fixtures and
# arbitrary Python scripts subject to the unknown-input fallback.
CI_TEST = re.compile(r"\.github/tests/test_[a-zA-Z0-9_]+\.py")


def unmodeled_inputs(changed: set[str], graph: dict[str, set[str]], files: set[str]) -> list[str]:
    """The same unknown-input fallback for lane admission and individual test selection."""
    modeled = set().union(*graph.values()) if graph else set()
    return sorted(
        path for path in changed - modeled
        if not MODULE.search(path) and not path.endswith(".md") and not is_declaration(path)
        and not (path in files and CI_TEST.fullmatch(path))
    )


#: Runtime built-ins, never repository files.
BUILTIN = re.compile(r"^(?:bun|node):")
#: A line of Bun's output that says why the graph failed, rather than a warning before it.
FAILURE = re.compile(r"\berror\b|could not|cannot|panic", re.IGNORECASE)



def normalized(path: str) -> str:
    return path.replace("\\", "/").removeprefix("./")


#: How Bun resolves an extensionless relative specifier.
RESOLUTION = (
    "",
    ".ts",
    ".tsx",
    ".mts",
    ".cts",
    ".js",
    ".jsx",
    ".mjs",
    ".cjs",
    ".json",
    "/index.ts",
    "/index.tsx",
    "/index.js",
    "/index.jsx",
    "/index.mjs",
)


def repository_path(path: str, repo: Path) -> str:
    """The repository-relative form of an absolute path Bun reports.

    Bun reports real paths, so a repository under a symlinked directory (Linux /tmp, macOS /var)
    is resolved the same way.
    """
    return normalized(os.path.relpath(os.path.realpath(path), os.path.realpath(repo)))


def checked_out(path: str, files: set[str], untracked: Path | None = None) -> bool:
    """Whether `path` is a tracked file or, when `untracked` names the checkout, any file in it.

    Untracked files, such as generated code, are never changed, but their imports still count.
    """
    return path in files or (untracked is not None and not path.startswith("../") and (untracked / path).is_file())


def resolve_relative(directory: str, specifier: str, files: set[str], untracked: Path | None = None) -> str | None:
    """The file a relative specifier names from `directory`, ignoring a `?query` suffix."""
    base = posixpath.normpath(posixpath.join(directory, specifier.split("?")[0]))
    return next((base + suffix for suffix in RESOLUTION if checked_out(base + suffix, files, untracked)), None)


def build_imports(repo: Path, entries: list[str], bun: str, files: set[str]) -> dict[str, list[dict[str, object]]]:
    """Bun's metafile import edges for `entries`: each parsed file and the imports it declares.

    `metafile.ts` reads the entries, and the tracked `files` it finds `moduleSuffixes` variants
    among, from a file, so no command-line limit caps their number. It adds every import that names
    a repository file by more than a relative path, as edges to the absolute paths Bun resolves:
    tsconfig `paths` aliases, query-suffixed imports (`./icon.svg?react`), workspace packages and
    local dependencies imported by name, and React Native platform files (`./Button` naming
    `Button.ios.tsx` and `Button.android.tsx`).
    """
    with tempfile.TemporaryDirectory() as scratch:
        listed, metafile = Path(scratch) / "entries.json", Path(scratch) / "meta.json"
        listed.write_text(json.dumps({"entries": entries, "files": sorted(files)}), encoding="utf-8")
        subprocess.run(
            [bun, "--no-install", str(Path(__file__).with_name("metafile.ts")), str(listed), str(metafile)],
            cwd=repo,
            check=True,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        meta = json.loads(metafile.read_text(encoding="utf-8"))
    imports = {normalized(path): list(value.get("imports", [])) for path, value in meta["inputs"].items()}
    for importer, found in meta["resolved"].items():
        # Replaces Bun's own record of the import, which names it by specifier.
        declared = imports.setdefault(repository_path(importer, repo), [])
        originals = {item["original"] for item in found}
        declared[:] = [item for item in declared if item.get("path") not in originals]
        declared.extend(found)
    return imports


def test_inputs(repo: Path, entries: list[str], bun: str, files: set[str]) -> dict[str, set[str]]:
    """Each entry file's transitive repository inputs, from Bun's import edges.

    Every reachable module whose source names untracked inputs needs a declaration; all of them are
    reported together, so one run lists the complete set to declare.
    """
    edges, undeclared = module_edges(repo, entries, bun, files, declared_edges(repo, files))
    if undeclared:
        # Imports alone cannot prove the dependencies of runtime file reads.
        raise ValueError(
            f"Undeclared non-import dependencies in {', '.join(undeclared)}; add reader-owned declarations "
            "(`ci-esta bun-declarations` lists them with the reads it found)"
        )
    if missing := sorted(set(entries) - set(edges)):
        raise ValueError(f"Bun reported no inputs for {', '.join(missing)}")
    graph = {}
    for entry in entries:
        seen, queue = {entry}, [entry]
        while queue:
            for target in edges.get(queue.pop(), ()):
                if target not in seen:
                    seen.add(target)
                    queue.append(target)
        graph[entry] = {file_of(node) for node in seen}
    return graph


def audit_declarations(repo: Path, entries: list[str], bun: str, files: set[str]) -> DeclarationAudit:
    """What an adopter must add, may delete and should merge, from one traversal of every test."""
    declarations = declared_edges(repo, files)
    edges, undeclared = module_edges(repo, entries, bun, files, declarations)
    reached = set(edges) | {file_of(node) for targets in edges.values() for node in targets}
    return DeclarationAudit(
        undeclared=undeclared,
        unreached=sorted(reader for reader in declarations if reader not in reached and MODULE.search(reader)),
        crowded=crowded_sidecars(files),
    )


def module_edges(
    repo: Path, entries: list[str], bun: str, files: set[str], declarations: dict[str, set[str]]
) -> tuple[dict[str, set[str]], list[str]]:
    """Direct import and declaration edges of every module reachable from `entries`, and the reachable
    modules that name untracked inputs without a declaration.

    Bun leaves an import it tree-shakes away unresolved (`external` with its relative specifier) and
    does not parse that module, so such modules are resolved here and built as further entry points
    until no new file appears. Package and built-in imports (`bun:test`, and `bun:wrap`, which Bun
    adds for a module using `require`) are not repository files, nor is a relative path into
    `node_modules`, which the lockfile covers; an import Bun resolved to a path the planner cannot
    map fails the graph rather than losing the edge.
    """
    edges: dict[str, set[str]] = {}
    undeclared: set[str] = set()
    pending = list(entries)
    while pending:
        imports = build_imports(repo, pending, bun, files)
        pending = []
        for importer, declared in imports.items():
            if (importer in files and MODULE.search(importer) and importer not in declarations
                    and names_untracked_inputs((repo / importer).read_text(encoding="utf-8"))):
                undeclared.add(importer)
            targets = edges.setdefault(importer, set())
            targets.update(declarations.get(importer, ()))
            for item in declared:
                specifier = str(item.get("path", ""))
                if BUILTIN.match(specifier) or (
                    specifier.startswith(".") and "node_modules" in PurePosixPath(normalized(specifier)).parts
                ):
                    continue
                if os.path.isabs(specifier):
                    target = repository_path(specifier, repo)
                elif not item.get("external") and checked_out(normalized(specifier), files, repo):
                    # Bun 1.4 names an import of another entry point, or of an untracked file such as
                    # generated code, by its repository path; the untracked file's own imports still count.
                    target = normalized(specifier)
                elif specifier.startswith("."):
                    # A relative specifier: an import Bun left unresolved, or (Bun 1.3) one to another entry point.
                    target = resolve_relative(posixpath.dirname(importer), specifier, files, repo)
                    if target is None:
                        raise ValueError(f"cannot resolve {specifier!r} imported by {importer}")
                elif item.get("external"):
                    continue
                else:
                    # Bun resolved it, but to no path the planner can name: never drop the edge.
                    raise ValueError(f"cannot map {specifier!r} imported by {importer}")
                targets.add(target)
                if (
                    checked_out(target, files, repo)
                    and target not in edges
                    and target not in imports
                    and MODULE.search(target)
                ):
                    pending.append(target)
            for target in declarations.get(importer, ()):
                if target not in edges and target not in imports and target in files and MODULE.search(target):
                    pending.append(target)
        pending = sorted(set(pending))
    return edges, sorted(undeclared)


def failure(error: Exception) -> str:
    """Why the graph failed: the first line of Bun's output that reads as an error, else its last lines.

    Bun prints warnings, such as its own about tsconfig `moduleSuffixes`, before the error that
    failed the build, so the first line alone can hide it.
    """
    lines = [line.strip() for line in (getattr(error, "stderr", "") or str(error)).splitlines() if line.strip()]
    found = next((line for line in lines if FAILURE.search(line)), None)
    return found or " | ".join(lines[-3:]) or repr(error)


def test_preloads(repo: Path, files: set[str]) -> list[str]:
    """Repository files any `bunfig*.toml` preloads before tests, top-level or under `[test]`.

    Which tests run under which configuration is a command-line choice the planner cannot see, so
    every declared preload counts for every Bun test. A package preload is covered by the lockfile.
    """
    preloads = set()
    for config in sorted(path for path in files if BUNFIG.search(path)):
        settings = tomllib.loads((repo / config).read_text(encoding="utf-8"))
        for section in (settings, settings.get("test", {})):
            declared = section.get("preload", [])
            for entry in [declared] if isinstance(declared, str) else declared:
                path = resolve_relative(posixpath.dirname(config), entry, files)
                if path is None and entry.startswith("."):
                    raise ValueError(f"{config} preloads {entry!r}, which is not a tracked file")
                if path is not None:
                    preloads.add(path)
    return sorted(preloads)


def bun_lane_reasons(
    repo: Path,
    lanes: dict[str, Lane],
    changed: set[str],
    bun: str = "bun",
    environment: list[str] | None = BUN_ENVIRONMENT_FILES,
    *,
    admitted: set[str] | None = None,
    downstream_workflows: set[str] | None = None,
    selected_files: set[str] | None = None,
) -> dict[str, list[str]]:
    """Reasons each lane with Bun tests is selected; lanes without Bun tests are absent.

    `environment` is the bun-environment rule's patterns; a change to one runs every Bun lane.
    If supplied, `selected_files` collects the tracked tests reached by observed graph edges.
    """
    from pytest_selective.impact_graph import matches, within

    def unmapped_reasons(paths: set[str]) -> dict[str, list[str]]:
        reason = "full-suite fallback: unmapped affected Bun test: " + ", ".join(sorted(paths))
        return {name: [reason] for name in lanes}

    files = tracked_files(repo)
    deleted = changed - set(files)
    tests = test_files(files)
    candidates = {
        test
        for test in [*tests, *test_files(deleted)]
        if any(within(test, root) for lane in lanes.values() for root in lane.roots)
    }
    unclaimed = {test for test in candidates if not any(lane.contains_test(test) for lane in lanes.values())}
    if removed := unclaimed & deleted:
        return unmapped_reasons(removed)
    # Keep every lane in membership checks, but only build graphs needed to decide
    # pending work. An admitted full-contract lane cannot justify skipping anything.
    admitted = admitted or set()
    selected_files = set() if selected_files is None else selected_files
    lane_tests = {name: [test for test in tests if lane.contains_test(test)]
                  for name, lane in lanes.items() if name not in admitted}
    lane_deleted = {
        name: [path for path in test_files(deleted) if lane.contains_test(path)]
        for name, lane in lanes.items() if name not in admitted
    }
    bun_lanes = [name for name in lane_tests if lane_tests[name] or lane_deleted[name]]
    if not bun_lanes and not unclaimed:
        return {}
    reasons: dict[str, list[str]] = {
        name: [f"deleted test: {path}" for path in lane_deleted[name]] for name in bun_lanes
    }
    fired = sorted(path for path in changed if environment is not None and matches(path, environment))
    if fired:
        if unclaimed:
            return unmapped_reasons(unclaimed)
        for name in bun_lanes:
            reasons[name].extend(f"rule bun-environment: {path}" for path in fired)
        return reasons
    executable = shutil.which(bun)
    present = sorted({test for name in bun_lanes for test in lane_tests[name]} | unclaimed)
    try:
        if executable is None:
            raise FileNotFoundError(f"{bun} is not installed")
        preloads = test_preloads(repo, set(files))
        entries = sorted(set(present) | set(preloads))
        graph = test_inputs(repo, entries, executable, set(files)) if present else {}
    except DependencyDeclarationError:
        raise
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        reason = f"full-suite fallback: Bun module graph unavailable: {failure(error)}"
        return {name: [reason] for name in (lanes if unclaimed else bun_lanes)}
    # WorkflowGraph already evaluated these downstream workflows. A test or preload
    # can still read their YAML, so keep the complete change set for dependency edges.
    if unknown := unmodeled_inputs(changed - (downstream_workflows or set()), graph, set(files)):
        reason = f"full-suite fallback: undeclared non-import input: {unknown[0]}"
        return {name: [reason] for name in (lanes if unclaimed else bun_lanes)}
    preload_changed = any(graph[path] & changed for path in preloads if present)
    if unmapped := {test for test in unclaimed if preload_changed or graph[test] & changed}:
        return unmapped_reasons(unmapped)
    for preload in preloads if present else ():
        if hit := sorted(graph[preload] & changed):
            for name in bun_lanes:
                reasons[name].append(f"Bun test preload: {preload} (bundles {', '.join(hit)})")
                selected_files.update(lane_tests[name])
    for name in bun_lanes:
        for test in lane_tests[name]:
            if hit := sorted(graph[test] & changed):
                reasons[name].append(f"affected Bun test: {test} (bundles {', '.join(hit)})")
                selected_files.add(test)
    return reasons
