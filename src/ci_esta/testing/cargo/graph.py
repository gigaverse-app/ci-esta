"""Cargo dependency graph (`cargo-selective/graph/v1`), package fallback, and `CargoRunner`."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field
from selective_deps import file_of

from ci_esta.testing.cargo.models import CARGO_ENVIRONMENT_FILES, CARGO_ENVIRONMENT_NAMES
from ci_esta.testing.cargo.workspace import CargoWorkspace, TargetKind, load_workspace
from ci_esta.testing.native.lanes import native_lane_reasons
from ci_esta.testing.native.runner import InputGraph, environment_patterns, failure, matches_environment

try:
    CI_ESTA_VERSION = _pkg_version("ci-esta")
except PackageNotFoundError:
    CI_ESTA_VERSION = "0.0.0"

if TYPE_CHECKING:
    from pytest_selective.ci import Lane

CI_TEST = re.compile(r"\.github/tests/test_[a-zA-Z0-9_]+\.py")
_DOC_DIRS = ("docs/", "doc/", "website/", "book/")
_MODULE_GRAPH_SOURCE = "Cargo module dependency graph (cargo-selective) and shared dependency declarations"
_PACKAGE_GRAPH_SOURCE = "Cargo package dependency graph and shared dependency declarations"


class GraphGenerator(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    version: str


class GraphTarget(BaseModel):
    model_config = ConfigDict(frozen=True)

    file: str
    package: str
    kind: TargetKind
    name: str
    binary_id: str
    test: bool
    doctest: bool
    inputs: list[str] = Field(default_factory=list)


class AnyScope(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: Literal["any"] = "any"


class DirScope(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: Literal["dir"] = "dir"
    path: str


class FileScope(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: Literal["file"] = "file"
    path: str


class PackageScope(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: Literal["package"] = "package"
    package: str = Field(validation_alias=AliasChoices("package", "name", "path"))


UnresolvedScope = Annotated[AnyScope | DirScope | FileScope | PackageScope, Field(discriminator="kind")]


class UnresolvedDependency(BaseModel):
    model_config = ConfigDict(frozen=True)

    file: str
    line: int | None = None
    kind: str
    scope: UnresolvedScope
    reason: str = ""


class CargoGraph(BaseModel):
    """Wire contract matching `cargo-selective/graph/v1`."""

    model_config = ConfigDict(frozen=True)

    schema_version: Literal["cargo-selective/graph/v1"] = "cargo-selective/graph/v1"
    generator: GraphGenerator
    precision: Literal["module", "package"]
    workspace_root: str = "."
    global_inputs: list[str] = Field(default_factory=list)
    targets: list[GraphTarget] = Field(default_factory=list)
    edges: dict[str, list[str]] = Field(default_factory=dict)
    directory_inputs: dict[str, list[str]] = Field(default_factory=dict)
    unresolved: list[UnresolvedDependency] = Field(default_factory=list)


def _files_under_dir(directory: str, files: set[str]) -> set[str]:
    clean = directory.replace("\\", "/").strip("/")
    if not clean or clean == ".":
        return set(files)
    prefix = f"{clean}/"
    return {path for path in files if path == clean or path.startswith(prefix)}


def _owner_package(path: str, roots_longest_first: list[tuple[str, str]]) -> str | None:
    for root, pkg_name in roots_longest_first:
        if root == "." or path == root or path.startswith(f"{root}/"):
            return pkg_name
    return None


def package_graph(workspace: CargoWorkspace, files: set[str]) -> CargoGraph:
    """Permanent package-level fallback graph preserving Invariant I6 (non-transitive dev-deps).

    - Files inside a package directory belong to `package:<name>` (assigned to the most specific
      package root when nested), except standalone `test`/`example`/`bench` target root files,
      which depend only on their own file + `package:<name>` + `dev_deps`.
    - Normal/build/proc-macro path dependencies connect `package:<name>` -> `package:<dep>`
      transitively.
    - Dev dependencies attach directly onto every `test=true` target's `inputs` (including `lib`,
      `proc-macro`, `bin`, `test`, `example`, `bench`) without routing `package:<name>` through
      them so `dev_deps` remain non-transitive.
    """
    standalone_roots = {t.file for t in workspace.targets if t.kind in {"test", "example", "bench"}}
    roots_longest_first = sorted(
        ((pkg.package_root, pkg.name) for pkg in workspace.packages.values()),
        key=lambda item: (0 if item[0] == "." else len(item[0].split("/")), len(item[0])),
        reverse=True,
    )
    pkg_files: dict[str, set[str]] = {name: set() for name in workspace.packages}
    for path in files:
        if path in standalone_roots:
            continue
        owner = _owner_package(path, roots_longest_first)
        if owner is not None:
            pkg_files[owner].add(path)

    edges: dict[str, list[str]] = {}
    for name, pkg in sorted(workspace.packages.items()):
        deps = set(pkg_files[name])
        if pkg.manifest_path in files:
            deps.add(pkg.manifest_path)
        if pkg.build_script and pkg.build_script in files:
            deps.add(pkg.build_script)
        deps.update(f"package:{dep}" for dep in pkg.normal_deps if dep in workspace.packages)
        edges[f"package:{name}"] = sorted(deps)

    graph_targets: list[GraphTarget] = []
    for target in workspace.targets:
        pkg = workspace.packages[target.package]
        target_inputs = [target.file, f"package:{target.package}"]
        if target.test:
            target_inputs.extend(f"package:{dep}" for dep in pkg.dev_deps if dep in workspace.packages)
        graph_targets.append(
            GraphTarget(
                file=target.file,
                package=target.package,
                kind=target.kind,
                name=target.name,
                binary_id=target.binary_id,
                test=target.test,
                doctest=target.doctest,
                inputs=sorted(set(target_inputs)),
            )
        )

    return CargoGraph(
        generator=GraphGenerator(name="ci-esta", version=CI_ESTA_VERSION),
        precision="package",
        workspace_root=workspace.workspace_root,
        global_inputs=list(CARGO_ENVIRONMENT_NAMES),
        targets=graph_targets,
        edges=edges,
    )


def _resolve_executable(repo: Path, executable: str) -> str | None:
    if os.sep in executable or "/" in executable or (os.altsep and os.altsep in executable):
        candidate = Path(executable)
        target = candidate if candidate.is_absolute() else repo / candidate
        return shutil.which(str(target))
    return shutil.which(executable)


def _validate_graph_targets(graph: CargoGraph, workspace: CargoWorkspace) -> None:
    expected = {t.file: t.binary_id for t in workspace.test_targets}
    actual = {t.file: t.binary_id for t in graph.targets if t.test}
    if expected != actual:
        missing = sorted(set(expected) - set(actual))
        extra = sorted(set(actual) - set(expected))
        mismatched = sorted(f for f in set(expected) & set(actual) if expected[f] != actual[f])
        parts = []
        if missing:
            parts.append(f"missing={missing}")
        if extra:
            parts.append(f"extra={extra}")
        if mismatched:
            parts.append(f"binary_id_mismatch={mismatched}")
        raise ValueError(f"cargo-selective targets do not match cargo metadata ({'; '.join(parts)})")


def load_graph(
    repo: Path,
    workspace: CargoWorkspace,
    files: set[str],
    *,
    selector: Literal["auto", "package", "module"] = "auto",
    cargo_selective: str = "cargo-selective",
) -> tuple[CargoGraph, list[str]]:
    """Load `cargo-selective/graph/v1`, falling back to `package_graph` when `selector == 'auto'`."""
    if selector == "package":
        return package_graph(workspace, files), []
    executable = _resolve_executable(repo, cargo_selective)
    if executable is None:
        if selector == "module":
            raise ValueError(f"{cargo_selective} is not installed (selector='module' requires it)")
        return package_graph(workspace, files), [f"{cargo_selective} not found; using package-level Cargo graph"]
    command = [executable, "graph", "--format", "json", "--repo-root", str(repo.resolve())]
    if workspace.manifest_path != "Cargo.toml":
        command.extend(["--manifest-path", str((repo / workspace.manifest_path).resolve())])
    try:
        completed = subprocess.run(command, cwd=repo, check=True, capture_output=True, text=True)
        graph = CargoGraph.model_validate_json(completed.stdout)
        _validate_graph_targets(graph, workspace)
        return graph, []
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        if selector == "module":
            raise ValueError(f"{cargo_selective} graph failed: {failure(error)}") from error
        return (
            package_graph(workspace, files),
            [f"{cargo_selective} failed ({failure(error)}); falling back to package-level Cargo graph"],
        )


def close_cargo_graph(
    cargo_graph: CargoGraph,
    tests: list[str],
    files: set[str],
    declarations: Mapping[str, set[str]],
) -> InputGraph:
    """Expand `directory_inputs`, resolve `unresolved` scopes/declarations, and compute closure."""
    adj: dict[str, set[str]] = {node: set(targets) for node, targets in cargo_graph.edges.items()}
    for reader, dirs in cargo_graph.directory_inputs.items():
        bucket = adj.setdefault(reader, set())
        for directory in dirs:
            bucket.update(_files_under_dir(directory, files))
    for reader, declared in declarations.items():
        adj.setdefault(reader, set()).update(declared)

    undeclared_any: set[str] = set()
    for item in cargo_graph.unresolved:
        if item.file in declarations:
            continue
        scope = item.scope
        if scope.kind == "dir":
            adj.setdefault(item.file, set()).update(_files_under_dir(scope.path, files))
        elif scope.kind == "file":
            adj.setdefault(item.file, set()).add(scope.path)
        elif scope.kind == "package":
            adj.setdefault(item.file, set()).add(f"package:{scope.package}")
        else:
            undeclared_any.add(item.file)

    targets_by_file = {t.file: t for t in cargo_graph.targets if t.test}
    inputs: dict[str, set[str]] = {}
    reached_undeclared: set[str] = set()
    for test in tests:
        target = targets_by_file.get(test)
        if target is None:
            continue
        seen = {test, *target.inputs}
        queue = list(seen)
        while queue:
            node = queue.pop()
            if node in undeclared_any:
                reached_undeclared.add(node)
            for nxt in adj.get(node, ()):
                if nxt not in seen:
                    seen.add(nxt)
                    queue.append(nxt)
        inputs[test] = {file_of(node) for node in seen if not node.startswith("package:")}

    if reached_undeclared:
        raise ValueError(
            f"Undeclared non-import dependencies in {', '.join(sorted(reached_undeclared))}; "
            "add reader-owned declarations in .gv-dependency.yaml"
        )

    env_patterns = environment_patterns(CARGO_ENVIRONMENT_NAMES)
    extra_globals = {
        path
        for path in cargo_graph.global_inputs
        if path in files and not matches_environment(path, env_patterns)
    }
    setup = {"workspace": extra_globals} if extra_globals else {}
    source = _MODULE_GRAPH_SOURCE if cargo_graph.precision == "module" else _PACKAGE_GRAPH_SOURCE
    return InputGraph(inputs=inputs, setup=setup, source=source)


def _looks_like_deleted_rust_target(path: str) -> bool:
    if not path.endswith(".rs"):
        return False
    wrapped = f"/{path}"
    return (
        "/tests/" in wrapped
        or "/src/bin/" in wrapped
        or wrapped.endswith(("/src/lib.rs", "/src/main.rs", "/lib.rs", "/main.rs"))
    )


@dataclass
class CargoRunner:
    """Native selection runner backed by `cargo-selective/graph/v1` with package-graph fallback."""

    manifest_path: str = "Cargo.toml"
    selector: Literal["auto", "package", "module"] = "auto"
    cargo_selective: str = "cargo-selective"
    name: str = "cargo"
    display_name: str = "Cargo"
    environment: tuple[str, ...] = CARGO_ENVIRONMENT_NAMES
    graph_kind: str = "dependency graph"
    setup_label: str = "workspace setup"
    dependency_verb: str = "depends on"
    _last_precision: Literal["module", "package"] | None = field(default=None, init=False, repr=False)
    _last_warnings: list[str] = field(default_factory=list, init=False, repr=False)
    _package_roots: tuple[str, ...] = field(default=(), init=False, repr=False)

    @property
    def last_precision(self) -> Literal["module", "package"] | None:
        return self._last_precision

    @property
    def last_warnings(self) -> list[str]:
        return list(self._last_warnings)

    def tests(self, repo: Path, files: set[str]) -> list[str]:
        if not (repo / self.manifest_path).is_file():
            return []
        rs_files = {path for path in files if path.endswith(".rs")}
        if not rs_files:
            return []
        workspace = load_workspace(repo, manifest_path=self.manifest_path)
        live = {t.file for t in workspace.test_targets}
        matched = {path for path in rs_files if path in live}
        # Lane admission also invokes `tests` on deleted paths to catch removed test targets.
        for path in rs_files - matched:
            if not (repo / path).exists() and _looks_like_deleted_rust_target(path):
                matched.add(path)
        return sorted(matched)

    def graph(
        self,
        repo: Path,
        tests: list[str],
        files: set[str],
        declarations: Mapping[str, set[str]],
    ) -> InputGraph:
        if not tests:
            return InputGraph(inputs={}, setup={}, source=_PACKAGE_GRAPH_SOURCE)
        workspace = load_workspace(repo, manifest_path=self.manifest_path)
        self._package_roots = tuple(pkg.package_root for pkg in workspace.packages.values())
        cargo_graph, warnings = load_graph(
            repo, workspace, files, selector=self.selector, cargo_selective=self.cargo_selective
        )
        self._last_precision = cargo_graph.precision
        self._last_warnings = warnings
        return close_cargo_graph(cargo_graph, tests, files, declarations)

    def can_ignore(self, path: str, files: set[str]) -> bool:
        if path.endswith(".rs"):
            return True
        if path in files and CI_TEST.fullmatch(path):
            return True
        # Invariant I6: never blanket-exempt `.md`. In `module` precision, `cargo-selective` has
        # verified every file read so unmodeled `.md` files are provably unread. In `package`
        # precision, only dedicated doc directories outside every package root may be ignored;
        # root README.md/CHANGELOG.md and in-package `.md` files are never auto-ignored.
        if path.endswith(".md"):
            if self._last_precision == "module":
                return True
            if path.startswith(_DOC_DIRS) and not any(
                root == "." or path == root or path.startswith(f"{root}/") for root in self._package_roots
            ):
                return True
        return False


def cargo_lane_reasons(
    repo: Path,
    lanes: dict[str, Lane],
    changed: set[str],
    environment: list[str] | None = CARGO_ENVIRONMENT_FILES,
    *,
    manifest_path: str = "Cargo.toml",
    selector: Literal["auto", "package", "module"] = "auto",
    cargo_selective: str = "cargo-selective",
    admitted: set[str] | None = None,
    downstream_workflows: set[str] | None = None,
    selected_files: set[str] | None = None,
) -> dict[str, list[str]]:
    """Reasons each lane with Cargo tests is selected; lanes without them are absent."""
    if not (repo / manifest_path).is_file():
        return {}
    return native_lane_reasons(
        CargoRunner(manifest_path=manifest_path, selector=selector, cargo_selective=cargo_selective),
        repo,
        lanes,
        changed,
        environment,
        admitted=admitted,
        downstream_workflows=downstream_workflows,
        selected_files=selected_files,
    )
