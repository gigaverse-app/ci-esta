"""Cargo dependency graph (`cargo-selective/graph/v1`), package fallback, and `CargoRunner`."""

from __future__ import annotations

import posixpath
import re
import subprocess
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _pkg_version
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator
from selective_deps import file_of

from ci_esta.git import tracked_files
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

_RUST_STRING_LIT = r'(?:r(#*)"([^"]*)"\1|"((?:[^"\\]|\\.)*)")'
_RUST_PATH_ATTR = re.compile(rf"#\s*\[[^\]]*\bpath\s*=\s*{_RUST_STRING_LIT}[^\]]*\]")
_RUST_INCLUDE_HEAD = re.compile(r'(?<![\w"\'\\])(include(?:_str|_bytes)?)\s*!\s*([(\[{])')
_RUST_SINGLE_LITERAL = re.compile(rf"^\s*{_RUST_STRING_LIT}\s*,?\s*$")
_RUST_MANIFEST_CONCAT = re.compile(
    rf'^\s*concat\s*!\s*[(\[{{]\s*env\s*!\s*[(\[{{]\s*"CARGO_MANIFEST_DIR"\s*[)\]}}]\s*,\s*{_RUST_STRING_LIT}\s*,?\s*[)\]}}]\s*,?\s*$'
)
_DELIM_CLOSE = {"(": ")", "[": "]", "{": "}"}


CargoUnits = Literal["tests", "all"]
CHECK_ENVIRONMENT = ("clippy.toml", ".clippy.toml", "rustfmt.toml", ".rustfmt.toml")


def _environment(units: CargoUnits) -> tuple[str, ...]:
    return CARGO_ENVIRONMENT_NAMES + (CHECK_ENVIRONMENT if units == "all" else ())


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

    schema_version: Literal["cargo-selective/graph/v1"]
    generator: GraphGenerator
    precision: Literal["module", "package"]
    workspace_root: str
    global_inputs: list[str]
    targets: list[GraphTarget]
    edges: dict[str, list[str]]
    directory_inputs: dict[str, list[str]]
    unresolved: list[UnresolvedDependency]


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


def _skip_rust_literal(text: str, i: int) -> tuple[int, bool]:
    """Advance past a Rust raw string, normal string, or char literal at `i`. Returns `(next_i, ok)`."""
    n = len(text)
    # Raw string: `r"..."`, `r#"..."#`, `br"..."`, `cr"..."`
    if text[i] == "r" and (i == 0 or not (text[i - 1].isalnum() or text[i - 1] == "_") or text[i - 1] in "bc"):
        j = i + 1
        while j < n and text[j] == "#":
            j += 1
        if j < n and text[j] == '"':
            hashes = j - (i + 1)
            end_marker = '"' + "#" * hashes
            found = text.find(end_marker, j + 1)
            return (found + len(end_marker), True) if found != -1 else (n, False)
    if text[i] == '"':
        j = i + 1
        while j < n:
            if text[j] == "\\" and j + 1 < n:
                j += 2
                continue
            if text[j] == '"':
                return j + 1, True
            j += 1
        return n, False
    if text[i] == "'":
        # Escaped char literal `'\''`, `'\\'`, `'\x22'`, `'\u{...}'`
        if i + 1 < n and text[i + 1] == "\\":
            j = i + 2
            if j < n:
                j += 1
            while j < n and text[j] != "'" and text[j] != "\n":
                j += 1
            return (j + 1, True) if j < n and text[j] == "'" else (i + 1, True)
        # Single-char literal like `'"'`, `'a'`, `'/'` (distinct from lifetime `'a`)
        if i + 2 < n and text[i + 1] not in ("'", "\n") and text[i + 2] == "'":
            return i + 3, True
    return i, True


def _strip_rust_comments(source: str) -> tuple[str, bool]:
    """Strip `//` and `/* ... */` comments outside Rust strings, raw strings, and char literals."""
    out: list[str] = []
    i, n = 0, len(source)
    while i < n:
        nxt, ok = _skip_rust_literal(source, i)
        if not ok:
            return "".join(out), False
        if nxt > i:
            out.append(source[i:nxt])
            i = nxt
            continue
        if source[i : i + 2] == "//":
            i += 2
            while i < n and source[i] != "\n":
                i += 1
        elif source[i : i + 2] == "/*":
            depth, i = 1, i + 2
            while i < n and depth > 0:
                if source[i : i + 2] == "/*":
                    depth += 1
                    i += 2
                elif source[i : i + 2] == "*/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            if depth > 0:
                return "".join(out), False
        else:
            out.append(source[i])
            i += 1
    return "".join(out), True


def _balanced_delim_arg(text: str, open_end: int, opener: str) -> str | None:
    closer = _DELIM_CLOSE[opener]
    depth, i, n = 1, open_end, len(text)
    while i < n and depth > 0:
        nxt, ok = _skip_rust_literal(text, i)
        if not ok:
            return None
        if nxt > i:
            i = nxt
            continue
        ch = text[i]
        if ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return text[open_end:i]
        i += 1
    return None


def _resolve_include_target(base_dir: str, raw_lit: str, files: set[str]) -> str | None:
    clean = raw_lit.replace("\\", "/")
    joined = posixpath.join(base_dir, clean.lstrip("/")) if clean.startswith("/") and base_dir != "." else (
        clean.lstrip("/") if clean.startswith("/") else posixpath.join(base_dir, clean)
    )
    normalized = posixpath.normpath(joined).removeprefix("./")
    return normalized if normalized in files else None


def _scan_rust_compile_includes(
    repo: Path,
    rs_file: str,
    pkg_root: str,
    files: set[str],
) -> tuple[set[tuple[str, bool]], bool]:
    """Scan a Rust source file for literal `include*!` and `#[path = "..."]` compile-time inputs."""
    file_path = repo / rs_file
    if not file_path.is_file():
        return set(), True
    try:
        cleaned, ok = _strip_rust_comments(file_path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return set(), True

    resolved: set[tuple[str, bool]] = set()
    unresolved = not ok
    base_dir = posixpath.dirname(rs_file) or "."

    for match in _RUST_PATH_ATTR.finditer(cleaned):
        literal = match.group(2) if match.group(2) is not None else match.group(3)
        if literal is None:
            continue
        target = _resolve_include_target(base_dir, literal, files)
        if target is not None:
            resolved.add((target, True))
        else:
            unresolved = True

    for match in _RUST_INCLUDE_HEAD.finditer(cleaned):
        is_rust_source = match.group(1) == "include"
        arg = _balanced_delim_arg(cleaned, match.end(), match.group(2))
        if arg is None:
            unresolved = True
            continue
        if '"OUT_DIR"' in arg:
            continue
        if lit_match := _RUST_SINGLE_LITERAL.match(arg):
            literal = lit_match.group(2) if lit_match.group(2) is not None else lit_match.group(3)
            target = _resolve_include_target(base_dir, literal or "", files)
        elif manifest_match := _RUST_MANIFEST_CONCAT.match(arg):
            literal = manifest_match.group(2) if manifest_match.group(2) is not None else manifest_match.group(3)
            target = _resolve_include_target(pkg_root, literal or "", files)
        else:
            unresolved = True
            continue
        if target is not None:
            resolved.add((target, is_rust_source))
        else:
            unresolved = True

    return resolved, unresolved


def _collect_cross_package_includes(
    workspace: CargoWorkspace,
    files: set[str],
    owner_nodes: Mapping[str, tuple[set[str], str, str]],
    roots_longest_first: list[tuple[str, str]],
) -> tuple[dict[str, set[str]], list[UnresolvedDependency]]:
    """Follow literal `include*!` and `#[path]` edges transitively, including non-`.rs` Rust modules."""
    extra_edges: dict[str, set[str]] = {}
    unresolved: list[UnresolvedDependency] = []
    for owner_node, (seed_files, pkg_root, owner_pkg) in owner_nodes.items():
        seen_rs: set[str] = set()
        queue = sorted(path for path in seed_files if path.endswith(".rs"))
        while queue:
            rs_file = queue.pop()
            if rs_file in seen_rs:
                continue
            seen_rs.add(rs_file)
            found, has_unresolved = _scan_rust_compile_includes(workspace.repo, rs_file, pkg_root, files)
            if found:
                bucket = extra_edges.setdefault(owner_node, set())
                for nxt, is_rust_source in found:
                    bucket.add(nxt)
                    if not (is_rust_source or nxt.endswith(".rs")):
                        continue
                    nxt_owner = _owner_package(nxt, roots_longest_first)
                    # A `#[path]` or `include!` crossing into another package or shared dir may
                    # load nested `mod child;` files relative to `nxt`'s directory regardless of suffix.
                    if nxt_owner != owner_pkg:
                        if nxt_owner is not None:
                            bucket.add(f"package:{nxt_owner}")
                        nxt_dir = posixpath.dirname(nxt)
                        sibling_rs = {p for p in _files_under_dir(nxt_dir, files) if p.endswith(".rs")}
                        bucket.update(sibling_rs)
                        for sib in sibling_rs:
                            if sib not in seen_rs:
                                queue.append(sib)
                    if nxt not in seen_rs:
                        queue.append(nxt)
            if has_unresolved:
                unresolved.append(
                    UnresolvedDependency(
                        file=rs_file,
                        kind="include",
                        scope=UnresolvedScope(kind="any"),
                        reason="Unresolved compile-time include!/#[path] target",
                    )
                )
    return extra_edges, unresolved


def _package_roots(workspace: CargoWorkspace) -> list[tuple[str, str]]:
    return sorted(
        ((pkg.package_root, pkg.name) for pkg in workspace.packages.values()),
        key=lambda item: (0 if item[0] == "." else len(item[0].split("/")), len(item[0])),
        reverse=True,
    )


def package_graph(workspace: CargoWorkspace, files: set[str]) -> CargoGraph:
    """Permanent package-level fallback graph preserving Invariant I6 (non-transitive dev-deps).

    - Files inside a package directory belong to `package:<name>` (assigned to the most specific
      package root when nested), including `example` targets as package compile inputs.
      Standalone testable `test`/`bench` root files depend only on their own file + `package:<name>`
      + `dev_deps`.
    - Normal/build/proc-macro path dependencies connect `package:<name>` -> `package:<dep>`
      transitively; literal `include*!` and `#[path]` edges are scanned across packages.
    - Dev dependencies attach directly onto every `test=true` or `doctest=true` target's `inputs`
      without routing `package:<name>` through them so `dev_deps` remain non-transitive.
    """
    standalone_roots = {t.file for t in workspace.targets if t.kind in {"test", "bench"} and t.test}
    roots_longest_first = _package_roots(workspace)
    pkg_files: dict[str, set[str]] = {name: set() for name in workspace.packages}
    for path in files:
        if path in standalone_roots:
            continue
        owner = _owner_package(path, roots_longest_first)
        if owner is not None:
            pkg_files[owner].add(path)

    owner_nodes: dict[str, tuple[set[str], str, str]] = {
        f"package:{name}": (pkg_files[name], pkg.package_root, name)
        for name, pkg in sorted(workspace.packages.items())
    }
    for target in workspace.targets:
        if target.file in standalone_roots:
            owner_nodes[target.file] = ({target.file}, workspace.packages[target.package].package_root, target.package)
    include_edges, unresolved = _collect_cross_package_includes(workspace, files, owner_nodes, roots_longest_first)

    edges: dict[str, list[str]] = {}
    for name, pkg in sorted(workspace.packages.items()):
        node = f"package:{name}"
        deps = set(pkg_files[name]) | include_edges.get(node, set())
        if pkg.manifest_path in files:
            deps.add(pkg.manifest_path)
        if pkg.build_script and pkg.build_script in files:
            deps.add(pkg.build_script)
        deps.update(f"package:{dep}" for dep in pkg.normal_deps if dep in workspace.packages)
        edges[node] = sorted(deps)
    for target_file, found in include_edges.items():
        if not target_file.startswith("package:"):
            edges[target_file] = sorted(found)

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
        schema_version="cargo-selective/graph/v1",
        generator=GraphGenerator(name="ci-esta", version=CI_ESTA_VERSION),
        precision="package",
        workspace_root=workspace.workspace_root,
        global_inputs=list(CARGO_ENVIRONMENT_NAMES),
        targets=graph_targets,
        edges=edges,
        directory_inputs={},
        unresolved=unresolved,
    )


def _validate_graph_targets(graph: CargoGraph, workspace: CargoWorkspace, *, units: CargoUnits = "tests") -> None:
    """Compare identities, including multiple targets with the same root."""

    from ci_esta.testing.cargo.workspace import CargoTarget

    def inventory(targets: Iterable[CargoTarget | GraphTarget]):
        return {
            (t.file, t.package, t.kind, t.name, t.binary_id, t.test, t.doctest)
            for t in targets if units == "all" or t.test or t.doctest
        }

    expected, actual = inventory(workspace.targets), inventory(graph.targets)
    if expected != actual:
        raise ValueError(
            "cargo-selective targets do not match cargo metadata "
            f"(missing={sorted(expected - actual)}, extra={sorted(actual - expected)})"
        )


def load_graph(
    repo: Path,
    workspace: CargoWorkspace,
    files: set[str],
    *,
    selector: Literal["auto", "package", "module"] = "auto",
    cargo_selective: str = "cargo-selective",
    units: CargoUnits = "tests",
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
        _validate_graph_targets(graph, workspace, units=units)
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


def build_graph_adjacency(
    cargo_graph: CargoGraph,
    files: set[str],
    declarations: Mapping[str, set[str]],
) -> tuple[dict[str, set[str]], set[str]]:
    """Expand directory inputs, declarations, and scoped unresolved reads into adjacency + `any`-scope readers."""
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
    return adj, undeclared_any


def reachable_nodes(seeds: Iterable[str], adj: Mapping[str, set[str]]) -> set[str]:
    seen = set(seeds)
    queue = list(seen)
    while queue:
        node = queue.pop()
        for nxt in adj.get(node, ()):
            if nxt not in seen:
                seen.add(nxt)
                queue.append(nxt)
    return seen


def _compile_packages(workspace: CargoWorkspace) -> set[str]:
    """Package nodes whose code can execute during compilation."""
    packages = workspace.packages.values()
    return {f"package:{dep}" for pkg in packages for dep in pkg.build_deps} | {
        f"package:{pkg.name}" for pkg in packages if pkg.proc_macro
    }


def _compile_graph(
    graph: CargoGraph, workspace: CargoWorkspace, adj: Mapping[str, set[str]]
) -> CargoGraph:
    """Runtime reads matter only in code that can execute during compilation."""
    runtime = {"fs_read", "process"}
    if not any(item.kind in runtime for item in graph.unresolved):
        return graph
    seeds = {pkg.build_script for pkg in workspace.packages.values() if pkg.build_script}
    seeds.update(_compile_packages(workspace))
    seeds.update(t.file for t in workspace.targets if t.kind == "proc-macro")
    compile_time = reachable_nodes(seeds, adj)
    unresolved = [item for item in graph.unresolved if item.kind not in runtime or item.file in compile_time]
    return graph.model_copy(update={"unresolved": unresolved})


def resolve_cargo_readers(
    cargo_graph: CargoGraph,
    files: set[str],
    declarations: Mapping[str, set[str]],
    workspace: CargoWorkspace | None,
    units: CargoUnits,
) -> tuple[CargoGraph, dict[str, set[str]], set[str]]:
    """Resolve exactly the same reader scopes for lane admission and declaration audits."""
    adj, undeclared_any = build_graph_adjacency(cargo_graph, files, declarations)
    if units == "all":
        if workspace is None:
            raise ValueError("Cargo compile units require workspace metadata")
        _validate_graph_targets(cargo_graph, workspace, units=units)
        filtered = _compile_graph(cargo_graph, workspace, adj)
        if filtered is not cargo_graph:
            cargo_graph = filtered
            adj, undeclared_any = build_graph_adjacency(cargo_graph, files, declarations)
        if cargo_graph.precision == "package":
            # A declaration on build.rs cannot bound reads inside its dependencies or macros.
            undeclared_any.update(_compile_packages(workspace))
            undeclared_any.update(
                pkg.build_script for pkg in workspace.packages.values()
                if pkg.build_script and pkg.build_script not in declarations
            )
    return cargo_graph, adj, undeclared_any


def target_seeds(
    graph: CargoGraph, workspace: CargoWorkspace | None, units: CargoUnits
) -> dict[str, set[str]]:
    """Union shared roots. Dev edges belong only on units, never on transitive package nodes."""
    seeds: dict[str, set[str]] = {}
    for target in graph.targets:
        if units == "tests" and not (target.test or target.doctest):
            continue
        inputs = seeds.setdefault(target.file, {target.file})
        inputs.update(target.inputs)
        if units == "all" and workspace is not None:
            inputs.update(f"package:{dep}" for dep in workspace.packages[target.package].dev_deps)
    return seeds


def _attribute_unmodeled_rust(
    workspace: CargoWorkspace, files: set[str], seeds: dict[str, set[str]], adj: dict[str, set[str]]
) -> None:
    # Either path can break resolution of the other (E0761). Follow actual consumers
    # across #[path] and package edges before falling back to directory ownership.
    for path in files:
        if path.endswith("/mod.rs"):
            twin = path.removesuffix("/mod.rs") + ".rs"
            if twin in files:
                adj.setdefault(twin, set()).add(path)
                adj.setdefault(path, set()).add(twin)
    modeled = reachable_nodes((node for inputs in seeds.values() for node in inputs), adj)
    roots = _package_roots(workspace)
    extra: dict[str, set[str]] = {}
    for path in files - modeled:
        if path.endswith(".rs") and (owner := _owner_package(path, roots)):
            extra.setdefault(owner, set()).add(path)
    # Excluded path dependencies have no units. Their changes reach members via package edges.
    for name in extra.keys() - set(workspace.workspace_members):
        adj.setdefault(f"package:{name}", set()).update(extra[name])
    for target in workspace.targets:
        if target.package in extra:
            seeds[target.file].update(extra[target.package])


def close_cargo_graph(
    cargo_graph: CargoGraph,
    tests: list[str],
    files: set[str],
    declarations: Mapping[str, set[str]],
    *,
    extra_ignored: frozenset[str] = frozenset(),
    units: CargoUnits = "tests",
    workspace: CargoWorkspace | None = None,
) -> InputGraph:
    """Expand directory inputs, resolve unresolved scopes/declarations, and compute closure."""
    cargo_graph, adj, undeclared_any = resolve_cargo_readers(cargo_graph, files, declarations, workspace, units)
    seeds = target_seeds(cargo_graph, workspace, units)
    if units == "all" and workspace is not None and cargo_graph.precision == "module":
        _attribute_unmodeled_rust(workspace, files, seeds, adj)

    inputs: dict[str, set[str]] = {}
    reached_undeclared: set[str] = set()
    for test in tests:
        if test not in seeds:
            continue
        seen = reachable_nodes(seeds[test], adj)
        reached_undeclared.update(seen & undeclared_any)
        inputs[test] = {file_of(node) for node in seen if not node.startswith("package:")}

    if reached_undeclared:
        packages = sorted(node.removeprefix("package:") for node in reached_undeclared if node.startswith("package:"))
        if packages:
            raise ValueError(
                f"Package precision cannot determine compile-time reads in {', '.join(packages)}. "
                "Install cargo-selective for module analysis."
            )
        audit = "ci-esta cargo-declarations" + (" --units all" if units == "all" else "")
        raise ValueError(
            f"Undeclared non-import dependencies in {', '.join(sorted(reached_undeclared))}; "
            "add reader-owned declarations in .gv-dependencies.yaml "
            f"(`{audit}` lists them with file:line:reason)"
        )

    env_patterns = environment_patterns(_environment(units))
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
    units: CargoUnits = "tests"

    @property
    def environment(self) -> tuple[str, ...]:
        return _environment(self.units)

    def tests(self, repo: Path, files: set[str]) -> list[str]:
        del repo
        if self.workspace is not None and self.workspace.manifest_path in files:
            live = {
                t.file for t in self.workspace.targets
                if self.units == "all" or t.test or (self.include_doctests and t.doctest)
            }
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
                can_ignore=_cargo_can_ignore("package", environment_patterns(self.environment)),
            )
        workspace = self.workspace or load_workspace(repo, manifest_path=self.manifest_path)
        if self.cargo_graph is not None:
            cargo_graph = self.cargo_graph
        else:
            cargo_graph, _warnings = load_graph(
                repo, workspace, files, selector=self.selector, cargo_selective=self.cargo_selective, units=self.units
            )
        return close_cargo_graph(
            cargo_graph,
            tests,
            files,
            declarations,
            extra_ignored=self.extra_ignored_paths,
            units=self.units,
            workspace=workspace,
        )

    def can_ignore(self, path: str, files: set[str]) -> bool:
        return path in files and bool(CI_TEST.fullmatch(path))


def _resolve_lane_manifests(repo: Path, lanes: dict[str, Lane], manifest_path: str) -> list[str]:
    if (repo / manifest_path).is_file():
        return [manifest_path]
    if manifest_path != "Cargo.toml":
        return []
    from pytest_selective.impact_graph import within

    candidates: list[str] = []
    for manifest in discover_cargo_manifests(repo):
        rel = repository_path(manifest, repo)
        rel_dir = rel.rsplit("/", 1)[0] if "/" in rel else "."
        if any(within(rel, root) or within(root, rel_dir) for lane in lanes.values() for root in lane.roots):
            candidates.append(rel)
    return candidates


def _fallback_rust_lanes(
    repo: Path,
    lanes: dict[str, Lane],
    changed: set[str],
    admitted: set[str],
    reason: str,
) -> dict[str, list[str]]:
    """Conservatively select every lane owning any Rust source (including custom target paths)."""
    from pytest_selective.impact_graph import within

    all_paths = set(tracked_files(repo)) | changed
    rs_paths = {path for path in all_paths if path.endswith(".rs")}
    if not rs_paths:
        return {}
    rust_lanes = [
        name
        for name, lane in lanes.items()
        if name not in admitted
        and any(lane.contains_test(path) or any(within(path, root) for root in lane.roots) for path in rs_paths)
    ]
    unclaimed = {
        path
        for path in rs_paths
        if not any(lane.contains_test(path) or any(within(path, root) for root in lane.roots) for lane in lanes.values())
    }
    target_lanes = [name for name in lanes if name not in admitted] if (unclaimed or not rust_lanes) else rust_lanes
    return {name: [reason] for name in target_lanes}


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
    manifests = _resolve_lane_manifests(repo, lanes, manifest_path)
    if not manifests:
        return {}
    if len(manifests) > 1:
        reason = f"full-suite fallback: multiple nested Cargo workspaces found: {', '.join(manifests)}"
        return _fallback_rust_lanes(repo, lanes, changed, admitted or set(), reason)

    resolved_manifest = manifests[0]
    try:
        workspace = load_workspace(repo, manifest_path=resolved_manifest)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        # Fallback across every lane containing any .rs file (including custom `[lib] path = "..."`!).
        reason = f"full-suite fallback: Cargo dependency graph unavailable: {failure(error)}"
        return _fallback_rust_lanes(repo, lanes, changed, admitted or set(), reason)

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
