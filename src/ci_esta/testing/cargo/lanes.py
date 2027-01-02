"""Workspace discovery and lane admission for Cargo tests and compile targets."""

from __future__ import annotations

import posixpath
import subprocess
import tomllib
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Literal

from ci_esta.git import tracked_files
from ci_esta.testing.cargo.graph import CargoGraph, CargoRunner, load_graph
from ci_esta.testing.cargo.models import CARGO_ENVIRONMENT_FILES
from ci_esta.testing.cargo.workspace import AmbiguousCargoTargets, CargoWorkspace, load_workspace
from ci_esta.testing.cargo_targets import _SKIP_MANIFEST_DIRS, discover_cargo_manifests, workspace_owns_member
from ci_esta.testing.native.lanes import native_lane_reasons
from ci_esta.testing.native.runner import failure, repository_path
from ci_esta.testing.repo_paths import in_repository_path

if TYPE_CHECKING:
    from pytest_selective.ci import Lane, LanePlan

    from ci_esta.testing.cargo.packages import WorkPlan


def _manifest_dir(manifest: str) -> str:
    return manifest.rsplit("/", 1)[0] if "/" in manifest else "."


def _tracked_manifests(repo: Path) -> list[str]:
    """Every tracked `Cargo.toml` in `repo` (plus root `Cargo.toml` on disk), shallowest first."""
    manifests = {
        path
        for path in tracked_files(repo)
        if PurePosixPath(path).name == "Cargo.toml"
        and not (set(PurePosixPath(path).parts[:-1]) & _SKIP_MANIFEST_DIRS)
    }
    if (repo / "Cargo.toml").is_file():
        manifests.add("Cargo.toml")
    return sorted(manifests, key=lambda path: (path.count("/"), path))


def _lane_names_manifest(
    repo: Path,
    name: str,
    lane: Lane,
    manifest: str,
    all_manifests: set[str],
    command_manifests: Mapping[str, set[str]],
) -> bool:
    """Whether `lane` explicitly names `manifest` via a Cargo command or a matching/enclosing root."""
    from pytest_selective.impact_graph import within

    if manifest in command_manifests.get(name, ()):
        return True
    mdir = _manifest_dir(manifest)
    for root in lane.roots:
        if root == mdir:
            return True
        if root == "." or not within(root, mdir):
            continue
        # If a deeper manifest sits between `mdir` and `root`, only match `manifest` when its
        # `[workspace]` actually owns that deeper directory (never when `exclude`d).
        deeper_dirs = [
            _manifest_dir(other)
            for other in all_manifests
            if other != manifest and within(root, _manifest_dir(other)) and within(_manifest_dir(other), mdir)
        ]
        if not deeper_dirs:
            return True
        nearest_deeper = max(deeper_dirs, key=len)
        try:
            doc = tomllib.loads((repo / manifest).read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            return True
        rel_deeper = nearest_deeper if mdir == "." else posixpath.relpath(nearest_deeper, mdir)
        if workspace_owns_member(doc, rel_deeper):
            return True
    return False


def _member_manifests(workspace: CargoWorkspace) -> set[str]:
    """Manifest paths whose own tests are actually in `workspace`'s member inventory.

    Excludes external path dependencies (`workspace.packages` outside `workspace.workspace_members`)
    because `cargo test --workspace` on `workspace` does not run those crates' tests.
    """
    return {
        workspace.manifest_path,
        *(
            workspace.packages[member].manifest_path
            for member in workspace.workspace_members
            if member in workspace.packages
        ),
    }


def _resolve_lane_manifests(
    repo: Path,
    lanes: dict[str, Lane],
    manifest_path: str,
    claimants: set[str] | None = None,
    command_manifests: Mapping[str, set[str]] | None = None,
) -> tuple[list[str], list[str]]:
    """Return `(named_manifests, all_manifests)` for `lanes` without treating unmentioned fixtures as workspaces."""
    if manifest_path != "Cargo.toml":
        found = [manifest_path] if (repo / manifest_path).is_file() else []
        return found, found

    all_manifests = _tracked_manifests(repo)
    if not all_manifests:
        return [], []

    cmd_map = command_manifests or {}
    all_set = set(all_manifests)
    named = [
        manifest
        for manifest in all_manifests
        if any(_lane_names_manifest(repo, name, lane, manifest, all_set, cmd_map) for name, lane in lanes.items())
    ]
    if "Cargo.toml" in all_set and "Cargo.toml" not in named:
        named.insert(0, "Cargo.toml")
    if not named and claimants and (claimants & set(lanes)):
        named = [repository_path(manifest, repo) for manifest in discover_cargo_manifests(repo)]
    return named, all_manifests


def _fallback_rust_lanes(
    repo: Path,
    lanes: dict[str, Lane],
    changed: set[str],
    admitted: set[str],
    reason: str,
    claimants: set[str] | None = None,
) -> dict[str, list[str]]:
    """Conservatively select every Cargo lane and claimant when metadata is unavailable.

    When no lane owns a Rust file or claims Cargo explicitly (for example an unscoped `just test`
    lane), fall back across every unadmitted lane in the Cargo view (`lanes`), preserving
    conservative execution. Python-only and Bun-only lanes are already filtered out of `lanes`.
    """
    from pytest_selective.impact_graph import within

    all_paths = set(tracked_files(repo)) | changed
    rs_paths = {path for path in all_paths if path.endswith(".rs")}
    if not rs_paths and not any(PurePosixPath(path).name == "Cargo.toml" for path in changed):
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
    claimant_lanes = [name for name in lanes if name in (claimants or set()) and name not in admitted]
    if rust_lanes or claimant_lanes:
        target_lanes = list(dict.fromkeys([*rust_lanes, *(claimant_lanes if unclaimed or not rust_lanes else ())]))
        return {name: [reason] for name in target_lanes}
    target_lanes = [name for name in lanes if name not in admitted]
    return {name: [reason] for name in target_lanes}


class CargoPlanCache:
    """One checkout snapshot shared by test and compile lanes for the duration of plan_work."""

    def __init__(self, repo: Path):
        self.repo = repo
        self.workspaces: dict[str, CargoWorkspace | Exception] = {}
        self.graphs: dict[str, CargoGraph | Exception] = {}

    def workspace(self, manifest: str) -> CargoWorkspace:
        if manifest not in self.workspaces:
            try:
                workspace = load_workspace(self.repo, manifest_path=manifest)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                self.workspaces[manifest] = error
            else:
                for path in _member_manifests(workspace):
                    self.workspaces[path] = workspace
        loaded = self.workspaces[manifest]
        if isinstance(loaded, Exception):
            raise loaded
        return loaded

    def graph(self, workspace: CargoWorkspace) -> CargoGraph:
        key = workspace.workspace_root
        if key not in self.graphs:
            try:
                graph, _ = load_graph(self.repo, workspace, set(tracked_files(self.repo)), units="all")
                self.graphs[key] = graph
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                self.graphs[key] = error
        loaded = self.graphs[key]
        if isinstance(loaded, Exception):
            raise loaded
        return loaded


def cargo_check_lanes(
    cache: CargoPlanCache,
    plan: LanePlan,
    lanes: dict[str, Lane],
    command_manifests: Mapping[str, set[str]],
    environment: list[str] | None,
    downstream_workflows: set[str],
) -> WorkPlan:
    """Finish non-test admission, grouping check lanes by the workspace their commands invoke."""
    from ci_esta.testing.cargo.packages import WorkPlan, full_arguments, plan_cargo_checks

    result = WorkPlan.model_validate(plan.model_dump())
    groups: dict[str, dict[str, Lane]] = {}
    covered: dict[str, set[str]] = {}
    for name, lane in lanes.items():
        if not plan.changed and not plan.lanes[name]:
            continue
        try:
            manifests = command_manifests.get(name)
            if manifests is None:
                named, _ = _resolve_lane_manifests(cache.repo, {name: lane}, "Cargo.toml", {name})
                manifests = set(named)
            if not manifests:
                raise ValueError("no Cargo manifest found")
            workspace = cache.workspace(min(manifests, key=lambda path: (path.count("/"), path)))
            if manifests - _member_manifests(workspace):
                raise ValueError("one lane spans multiple Cargo workspaces")
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            result.lanes[name] = True
            result.lane_reasons[name] = [f"full-suite fallback: Cargo workspace unavailable: {failure(error)}"]
            result.cargo_packages[name] = (
                full_arguments(error.workspace, name, lane)
                if isinstance(error, AmbiguousCargoTargets) else "--workspace"
            )
        else:
            groups.setdefault(workspace.manifest_path, {})[name] = lane
            covered[name] = _member_manifests(workspace)
    pending = {name: lanes[name] for name in covered if not result.lanes[name]}
    if pending:
        unmapped = _unmapped_manifest_reasons(
            cache.repo, pending, set(plan.changed), _tracked_manifests(cache.repo), covered
        )
        for name, reasons in unmapped.items():
            result.lanes[name] = True
            result.lane_reasons[name] = reasons
    for manifest, group in groups.items():
        workspace = cache.workspace(manifest)
        graph = None
        if not all(result.lanes[name] for name in group):
            try:
                graph = cache.graph(workspace)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                for name in group:
                    if not result.lanes[name]:
                        result.lanes[name] = True
                        result.lane_reasons[name] = [f"full-suite fallback: Cargo graph unavailable: {failure(error)}"]
        result = plan_cargo_checks(
            result, group, workspace, graph, environment=environment, downstream_workflows=downstream_workflows
        )
    return result


def _evaluate_workspace_lanes(
    repo: Path,
    resolved_manifest: str,
    lanes: dict[str, Lane],
    changed: set[str],
    environment: list[str] | None,
    *,
    selector: Literal["auto", "package", "module"],
    cargo_selective: str,
    admitted: set[str],
    downstream_workflows: set[str] | None,
    selected_files: set[str] | None,
    claimants: set[str],
    cache: CargoPlanCache | None,
) -> tuple[CargoWorkspace | None, dict[str, list[str]]]:
    try:
        workspace = cache.workspace(resolved_manifest) if cache else load_workspace(repo, manifest_path=resolved_manifest)
        graph = cache.graph(workspace) if cache else None
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        reason = f"full-suite fallback: Cargo dependency graph unavailable: {failure(error)}"
        return None, _fallback_rust_lanes(repo, lanes, changed, admitted, reason, claimants)
    reasons = native_lane_reasons(
        CargoRunner(
            manifest_path=resolved_manifest,
            selector=selector,
            cargo_selective=cargo_selective,
            workspace=workspace,
            cargo_graph=graph,
            include_doctests=True,
        ),
        repo,
        lanes,
        changed,
        environment,
        admitted=admitted,
        downstream_workflows=downstream_workflows,
        selected_files=selected_files,
        claimants=claimants,
    )
    return workspace, reasons


def _merge_reasons(target: dict[str, list[str]], addition: Mapping[str, list[str]]) -> None:
    for name, values in addition.items():
        bucket = target.setdefault(name, [])
        for value in values:
            if value not in bucket:
                bucket.append(value)


def _toml_doc(path: Path) -> dict[str, object]:
    try:
        parsed = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _ancestor_workspace_dep_path(repo: Path, cur_dir: str, dep_key: str) -> tuple[str, str] | None:
    """Resolve `dep = { workspace = true }` against the nearest ancestor `[workspace.dependencies]`."""
    current: str | None = cur_dir
    while current is not None:
        manifest = "Cargo.toml" if current == "." else f"{current}/Cargo.toml"
        doc = _toml_doc(repo / manifest)
        workspace = doc.get("workspace")
        if isinstance(workspace, dict):
            ws_deps = workspace.get("dependencies")
            if isinstance(ws_deps, dict):
                spec = ws_deps.get(dep_key)
                if isinstance(spec, dict) and isinstance(spec.get("path"), str):
                    return current, spec["path"]
            return None
        if current == ".":
            break
        parent = posixpath.dirname(current)
        current = "." if not parent or parent == current else parent
    return None


def _dep_table_paths(
    repo: Path,
    cur_dir: str,
    table: object,
) -> list[tuple[str, str]]:
    """Extract `(base_dir, raw_path)` pairs from one Cargo dependency table, including `workspace = true`."""
    if not isinstance(table, dict):
        return []
    found: list[tuple[str, str]] = []
    for key, spec in table.items():
        if not isinstance(spec, dict):
            continue
        if isinstance(spec.get("path"), str):
            found.append((cur_dir, spec["path"]))
        elif spec.get("workspace") is True:
            lookup = spec.get("package") if isinstance(spec.get("package"), str) else str(key)
            resolved = _ancestor_workspace_dep_path(repo, cur_dir, lookup)
            if resolved is not None:
                found.append(resolved)
    return found


def _manifest_input_dirs(repo: Path, manifest: str, all_manifests: list[str]) -> set[str]:
    """Directory of `manifest` plus transitive in-repo `path` dependency directories read purely from TOML."""
    from pytest_selective.impact_graph import within

    repo_resolved = repo.resolve()
    visited: set[str] = set()
    dirs: set[str] = set()
    queue = [manifest]
    while queue:
        current = queue.pop()
        if current in visited:
            continue
        visited.add(current)
        cur_dir = _manifest_dir(current)
        dirs.add(cur_dir)
        doc = _toml_doc(repo / current)
        if not doc:
            continue
        raw_paths: list[tuple[str, str]] = []
        for section in ("dependencies", "dev-dependencies", "build-dependencies"):
            raw_paths.extend(_dep_table_paths(repo, cur_dir, doc.get(section)))
        target = doc.get("target")
        if isinstance(target, dict):
            for cfg_table in target.values():
                if not isinstance(cfg_table, dict):
                    continue
                for section in ("dependencies", "dev-dependencies", "build-dependencies"):
                    raw_paths.extend(_dep_table_paths(repo, cur_dir, cfg_table.get(section)))
        workspace = doc.get("workspace")
        if isinstance(workspace, dict):
            raw_paths.extend(_dep_table_paths(repo, cur_dir, workspace.get("dependencies")))
            # Follow member manifests of an unmentioned sub-workspace so their path deps are included.
            for candidate in all_manifests:
                if candidate == current or candidate in visited:
                    continue
                cdir = _manifest_dir(candidate)
                if cur_dir == "." or (cdir != cur_dir and within(cdir, cur_dir)):
                    rel_member = cdir if cur_dir == "." else posixpath.relpath(cdir, cur_dir)
                    if workspace_owns_member(doc, rel_member):
                        queue.append(candidate)
        patch = doc.get("patch")
        if isinstance(patch, dict):
            for entries in patch.values():
                raw_paths.extend(_dep_table_paths(repo, cur_dir, entries))
        raw_paths.extend(_dep_table_paths(repo, cur_dir, doc.get("replace")))
        for base_dir, rel_path in raw_paths:
            base = repo_resolved if base_dir == "." else repo_resolved / base_dir
            dep_dir = in_repository_path((base / rel_path).resolve(), repo_resolved)
            if dep_dir is None:
                continue
            dirs.add(dep_dir)
            dep_manifest = "Cargo.toml" if dep_dir == "." else f"{dep_dir}/Cargo.toml"
            if dep_manifest not in visited and (repo / dep_manifest).is_file():
                queue.append(dep_manifest)
    return dirs


def _path_matches_manifest_dirs(path: str, input_dirs: set[str]) -> bool:
    from pytest_selective.impact_graph import within

    for directory in input_dirs:
        if directory == ".":
            if path.endswith((".rs", "Cargo.toml", "Cargo.lock")) or within(path, "src"):
                return True
        elif within(path, directory):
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
    claimants: set[str] | None = None,
    command_manifests: Mapping[str, set[str]] | None = None,
    cache: CargoPlanCache | None = None,
) -> dict[str, list[str]]:
    """Reasons each lane with Cargo tests is selected; lanes without them are absent."""
    if not lanes:
        return {}
    admitted_set = admitted or set()
    effective_claimants = set() if claimants is None else set(claimants)
    cmd_map = command_manifests or {}
    named_manifests, all_manifests = _resolve_lane_manifests(
        repo, lanes, manifest_path, effective_claimants, cmd_map
    )
    if not named_manifests:
        deleted_manifests = sorted(
            path for path in changed if PurePosixPath(path).name == "Cargo.toml" and not (repo / path).is_file()
        )
        if deleted_manifests:
            reason = f"full-suite fallback: Cargo manifest deleted: {', '.join(deleted_manifests)}"
            return _fallback_rust_lanes(repo, lanes, changed, admitted_set, reason, effective_claimants)
        unadmitted_claimants = [name for name in lanes if name in effective_claimants and name not in admitted_set]
        if unadmitted_claimants and any(path.endswith(".rs") for path in set(tracked_files(repo)) | changed):
            reason = "full-suite fallback: no Cargo manifest found for Cargo lane"
            return {name: [reason] for name in unadmitted_claimants}
        return {}
    if manifest_path == "Cargo.toml" and "Cargo.toml" not in named_manifests and len(named_manifests) > 1 and not cmd_map:
        reason = f"full-suite fallback: multiple nested Cargo workspaces found: {', '.join(named_manifests)}"
        return _fallback_rust_lanes(repo, lanes, changed, admitted_set, reason, effective_claimants)

    all_set = set(all_manifests)
    primary = named_manifests[0]
    primary_lanes = (
        lanes
        if primary == "Cargo.toml" or len(named_manifests) == 1
        else {
            name: lane
            for name, lane in lanes.items()
            if _lane_names_manifest(repo, name, lane, primary, all_set, cmd_map)
        }
    )
    workspace, reasons = _evaluate_workspace_lanes(
        repo,
        primary,
        primary_lanes,
        changed,
        environment,
        selector=selector,
        cargo_selective=cargo_selective,
        admitted=admitted_set,
        downstream_workflows=downstream_workflows,
        selected_files=selected_files,
        claimants=effective_claimants & set(primary_lanes),
        cache=cache,
    )
    if workspace is None or manifest_path != "Cargo.toml":
        return reasons

    # Track evaluated manifests per lane strictly by actual workspace membership (excluding
    # external path deps whose own tests do not run in the parent workspace).
    primary_members = _member_manifests(workspace)
    lane_covered: dict[str, set[str]] = {name: set(primary_members) for name in primary_lanes}
    cargo_owner_lanes = set(reasons) | (effective_claimants & set(lanes))

    for extra_manifest in named_manifests[1:]:
        extra_lanes = {
            name: lane
            for name, lane in lanes.items()
            if extra_manifest not in lane_covered.get(name, ())
            and _lane_names_manifest(repo, name, lane, extra_manifest, all_set, cmd_map)
        }
        if not extra_lanes:
            continue
        extra_ws, extra_reasons = _evaluate_workspace_lanes(
            repo,
            extra_manifest,
            extra_lanes,
            changed,
            environment,
            selector=selector,
            cargo_selective=cargo_selective,
            admitted=admitted_set,
            downstream_workflows=downstream_workflows,
            selected_files=selected_files,
            claimants=effective_claimants & set(extra_lanes),
            cache=cache,
        )
        if extra_ws is not None:
            members = _member_manifests(extra_ws)
            for name in extra_lanes:
                lane_covered.setdefault(name, set()).update(members)
        cargo_owner_lanes.update(extra_reasons)
        _merge_reasons(reasons, extra_reasons)

    pending = {name: lanes[name] for name in cargo_owner_lanes - admitted_set}
    _merge_reasons(reasons, _unmapped_manifest_reasons(repo, pending, changed, all_manifests, lane_covered))
    return reasons


def _unmapped_manifest_reasons(
    repo: Path,
    lanes: dict[str, Lane],
    changed: set[str],
    all_manifests: list[str],
    lane_covered: dict[str, set[str]],
) -> dict[str, list[str]]:
    """Check unevaluated manifests and their transitive path inputs without invoking Cargo on fixtures."""
    from pytest_selective.impact_graph import within

    reasons: dict[str, list[str]] = {}
    evaluated = {manifest for covered in lane_covered.values() for manifest in covered}
    for manifest in all_manifests:
        owners = [
            name for name, lane in lanes.items()
            if manifest not in lane_covered.get(name, ())
            and (manifest not in evaluated or any(within(manifest, root) for root in lane.roots))
        ]
        if not owners:
            continue
        input_dirs = _manifest_input_dirs(repo, manifest, all_manifests)
        hits = sorted(path for path in changed if _path_matches_manifest_dirs(path, input_dirs))
        if hits:
            reason = f"unmapped Cargo manifest input: {hits[0]} (under {manifest})"
            for name in owners:
                reasons.setdefault(name, []).append(reason)
    return reasons
