"""Cargo dependency graph (`cargo-selective/graph/v1`), package fallback, and `CargoRunner`."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator
from selective_deps import file_of

from ci_esta.testing.cargo.models import CARGO_ENVIRONMENT_FILES, CARGO_ENVIRONMENT_NAMES
from ci_esta.testing.cargo.workspace import CargoWorkspace, TargetKind, load_workspace
from ci_esta.testing.cargo_targets import discover_cargo_manifests
from ci_esta.testing.native.lanes import native_lane_reasons
from ci_esta.testing.native.runner import (
    InputGraph,
    environment_patterns,
    failure,
    matches_environment,
    repository_path,
    resolve_executable,
)
from ci_esta.workflow_graph import is_workflow

try:
    CI_ESTA_VERSION = _pkg_version("ci-esta")
except PackageNotFoundError:
    CI_ESTA_VERSION = "0.0.0"

if TYPE_CHECKING:
    from pytest_selective.ci import Lane

CI_TEST = re.compile(r"\.github/tests/test_[a-zA-Z0-9_]+\.py")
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


class UnresolvedScope(BaseModel):
    """Typed scope of an unresolved dependency emitted by `cargo-selective/graph/v1`."""

    model_config = ConfigDict(frozen=True)

    kind: Literal["any", "dir", "file", "package"] = "any"
    path: str | None = None
    package: str | None = Field(default=None, validation_alias=AliasChoices("package", "name", "path"))

    @model_validator(mode="after")
    def _validate_scope(self) -> UnresolvedScope:
        if self.kind in {"dir", "file"}:
            if not self.path:
                raise ValueError(f"UnresolvedScope(kind={self.kind!r}) requires 'path'")
            object.__setattr__(self, "package", None)
        elif self.kind == "package":
            if not self.package:
                raise ValueError("UnresolvedScope(kind='package') requires 'package'")
            object.__setattr__(self, "path", None)
        else:
            object.__setattr__(self, "path", None)
            object.__setattr__(self, "package", None)
        return self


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
      package root when nested), including `example` targets as package compile inputs.
      Standalone testable `test`/`bench` root files depend only on their own file + `package:<name>`
      + `dev_deps`.
    - Normal/build/proc-macro path dependencies connect `package:<name>` -> `package:<dep>`
      transitively.
    - Dev dependencies attach directly onto every `test=true` target's `inputs` without routing
      `package:<name>` through them so `dev_deps` remain non-transitive.
    """
    standalone_roots = {t.file for t in workspace.targets if t.kind in {"test", "bench"} and t.test}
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
        if target.test or target.doctest:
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
    try:
        executable = resolve_executable(repo, cargo_selective)
    except FileNotFoundError as exc:
        if selector == "module":
            raise ValueError(f"{cargo_selective} is not installed (selector='module' requires it)") from exc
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


def _cargo_can_ignore(
    precision: Literal["module", "package"],
    env_patterns: list[str],
    extra_ignored: frozenset[str] = frozenset(),
) -> Callable[[str, set[str]], bool]:
    """Build a pure, precision-scoped ignore predicate (never ignores deleted paths)."""

    def _ignore(path: str, current_files: set[str]) -> bool:
        if path not in current_files:
            return False
        if path in extra_ignored:
            return True
        if CI_TEST.fullmatch(path):
            return True
        if precision == "module":
            return not is_workflow(path) and not matches_environment(path, env_patterns)
        return False

    return _ignore


def close_cargo_graph(
    cargo_graph: CargoGraph,
    tests: list[str],
    files: set[str],
    declarations: Mapping[str, set[str]],
    *,
    extra_ignored: frozenset[str] = frozenset(),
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
        scope = item.scope
        # Declarations satisfy only `any` scopes; typed `dir`/`file`/`package` scopes always apply.
        if scope.kind == "dir" and scope.path is not None:
            adj.setdefault(item.file, set()).update(_files_under_dir(scope.path, files))
        elif scope.kind == "file" and scope.path is not None:
            adj.setdefault(item.file, set()).add(scope.path)
        elif scope.kind == "package" and scope.package is not None:
            adj.setdefault(item.file, set()).add(f"package:{scope.package}")
        elif scope.kind == "any" and item.file not in declarations:
            undeclared_any.add(item.file)

    targets_by_file = {t.file: t for t in cargo_graph.targets if t.test or t.doctest}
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
    return InputGraph(
        inputs=inputs,
        setup=setup,
        source=source,
        can_ignore=_cargo_can_ignore(cargo_graph.precision, env_patterns, extra_ignored),
    )


def _looks_like_rust_target(path: str) -> bool:
    """Pure path check matching conventional Cargo test/lib/bin root files (no disk/cargo I/O)."""
    if not path.endswith(".rs"):
        return False
    parts = path.split("/")
    if len(parts) == 1 and parts[0] in {"lib.rs", "main.rs"}:
        return True
    if len(parts) >= 2 and parts[-2] == "src" and parts[-1] in {"lib.rs", "main.rs"}:
        return True
    if len(parts) >= 2 and parts[-2] == "tests":
        return True
    if len(parts) >= 3 and parts[-3] == "tests" and parts[-1] == "main.rs":
        return True
    if len(parts) >= 3 and parts[-3] == "src" and parts[-2] == "bin":
        return True
    if len(parts) >= 4 and parts[-4] == "src" and parts[-3] == "bin" and parts[-1] == "main.rs":
        return True
    return False


@dataclass(frozen=True)
class CargoRunner:
    """Immutable native selection runner backed by `cargo-selective/graph/v1` with package fallback."""

    name: ClassVar[str] = "cargo"
    display_name: ClassVar[str] = "Cargo"
    environment: ClassVar[tuple[str, ...]] = CARGO_ENVIRONMENT_NAMES
    graph_kind: ClassVar[str] = "dependency graph"
    setup_label: ClassVar[str] = "workspace setup"
    dependency_verb: ClassVar[str] = "depends on"

    manifest_path: str = "Cargo.toml"
    selector: Literal["auto", "package", "module"] = "auto"
    cargo_selective: str = "cargo-selective"
    workspace: CargoWorkspace | None = None
    cargo_graph: CargoGraph | None = None
    include_doctests: bool = False
    extra_ignored_paths: frozenset[str] = frozenset()

    def tests(self, repo: Path, files: set[str]) -> list[str]:
        del repo
        if self.workspace is not None and self.workspace.manifest_path in files:
            live = {t.file for t in self.workspace.targets if t.test or (self.include_doctests and t.doctest)}
            return sorted(path for path in files if path in live)
        return sorted(path for path in files if _looks_like_rust_target(path))

    def graph(
        self,
        repo: Path,
        tests: list[str],
        files: set[str],
        declarations: Mapping[str, set[str]],
    ) -> InputGraph:
        if not tests:
            return InputGraph(
                inputs={},
                setup={},
                source=_PACKAGE_GRAPH_SOURCE,
                can_ignore=_cargo_can_ignore("package", environment_patterns(CARGO_ENVIRONMENT_NAMES)),
            )
        workspace = self.workspace or load_workspace(repo, manifest_path=self.manifest_path)
        if self.cargo_graph is not None:
            cargo_graph = self.cargo_graph
        else:
            cargo_graph, _warnings = load_graph(
                repo, workspace, files, selector=self.selector, cargo_selective=self.cargo_selective
            )
        return close_cargo_graph(
            cargo_graph,
            tests,
            files,
            declarations,
            extra_ignored=self.extra_ignored_paths,
        )

    def can_ignore(self, path: str, files: set[str]) -> bool:
        return path in files and bool(CI_TEST.fullmatch(path))


def _resolve_lane_manifest(repo: Path, lanes: dict[str, Lane], manifest_path: str) -> str | None:
    if (repo / manifest_path).is_file():
        return manifest_path
    if manifest_path != "Cargo.toml":
        return None
    from pytest_selective.impact_graph import within

    candidates: list[str] = []
    for manifest in discover_cargo_manifests(repo):
        rel = repository_path(manifest, repo)
        rel_dir = rel.rsplit("/", 1)[0] if "/" in rel else "."
        if any(
            within(rel, root) or within(root, rel_dir)
            for lane in lanes.values()
            for root in lane.roots
        ):
            candidates.append(rel)
    return candidates[0] if len(candidates) == 1 else None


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
    resolved_manifest = _resolve_lane_manifest(repo, lanes, manifest_path)
    if resolved_manifest is None:
        return {}
    workspace: CargoWorkspace | None = None
    try:
        workspace = load_workspace(repo, manifest_path=resolved_manifest)
    except (OSError, ValueError, subprocess.SubprocessError):
        # Leave workspace=None so native_lane_reasons turns missing/broken cargo into a clean fallback.
        workspace = None
    return native_lane_reasons(
        CargoRunner(
            manifest_path=resolved_manifest,
            selector=selector,
            cargo_selective=cargo_selective,
            workspace=workspace,
            include_doctests=True,
        ),
        repo,
        lanes,
        changed,
        environment,
        admitted=admitted,
        downstream_workflows=downstream_workflows,
        selected_files=selected_files,
    )
