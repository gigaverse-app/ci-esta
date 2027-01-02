"""Whole-lane admission for Cargo test targets."""

from __future__ import annotations

import posixpath
import subprocess
import tomllib
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Literal

from ci_esta.git import tracked_files
from ci_esta.testing.cargo.graph import CargoRunner
from ci_esta.testing.cargo.models import CARGO_ENVIRONMENT_FILES
from ci_esta.testing.cargo.workspace import CargoWorkspace, load_workspace
from ci_esta.testing.cargo_targets import _SKIP_MANIFEST_DIRS, discover_cargo_manifests, workspace_owns_member
from ci_esta.testing.native.lanes import native_lane_reasons
from ci_esta.testing.native.runner import failure, repository_path

if TYPE_CHECKING:
    from pytest_selective.ci import Lane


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
) -> tuple[CargoWorkspace | None, dict[str, list[str]]]:
    try:
        workspace = load_workspace(repo, manifest_path=resolved_manifest)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        reason = f"full-suite fallback: Cargo dependency graph unavailable: {failure(error)}"
        return None, _fallback_rust_lanes(repo, lanes, changed, admitted, reason, claimants)
    reasons = native_lane_reasons(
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
        claimants=claimants,
    )
    return workspace, reasons


def _merge_reasons(target: dict[str, list[str]], addition: Mapping[str, list[str]]) -> None:
    for name, values in addition.items():
        bucket = target.setdefault(name, [])
        for value in values:
            if value not in bucket:
                bucket.append(value)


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
) -> dict[str, list[str]]:
    """Reasons each lane with Cargo tests is selected; lanes without them are absent."""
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
    )
    if workspace is None or manifest_path != "Cargo.toml":
        return reasons

    # Track coverage strictly by actual workspace membership (excluding external path deps whose
    # own tests do not run in the parent workspace) and revisit every remaining named manifest.
    covered_manifests = _member_manifests(workspace)
    cargo_owner_lanes = set(reasons) | (effective_claimants & set(lanes))

    def evaluate_extra(extra_manifest: str, extra_lanes: dict[str, Lane]) -> None:
        if extra_manifest in covered_manifests or not extra_lanes:
            return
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
        )
        if extra_ws is not None:
            covered_manifests.update(_member_manifests(extra_ws))
        cargo_owner_lanes.update(extra_reasons)
        _merge_reasons(reasons, extra_reasons)

    for extra_manifest in named_manifests[1:]:
        evaluate_extra(
            extra_manifest,
            {
                name: lane
                for name, lane in lanes.items()
                if _lane_names_manifest(repo, name, lane, extra_manifest, all_set, cmd_map)
            },
        )

    # If a Cargo claimant's root contains nested manifest(s) but no manifest from any already
    # evaluated workspace (e.g. `roots: ["tools"]` over excluded `tools/fuzz/Cargo.toml`),
    # evaluate its top-level nested manifest(s) so upstream path-dependency edits are caught.
    # Roots that already contain a covered workspace member skip unmentioned test fixtures.
    from pytest_selective.impact_graph import within

    parent_root_manifests: dict[str, dict[str, Lane]] = {}
    for name, lane in lanes.items():
        if name not in effective_claimants:
            continue
        for root in lane.roots:
            if any(within(covered, root) for covered in covered_manifests):
                continue
            nested_under_root = [
                manifest
                for manifest in all_manifests
                if manifest not in covered_manifests and within(manifest, root)
            ]
            top_nested = [
                manifest
                for manifest in nested_under_root
                if not any(
                    other != manifest and within(manifest, _manifest_dir(other))
                    for other in nested_under_root
                )
            ]
            for manifest in top_nested:
                parent_root_manifests.setdefault(manifest, {})[name] = lane

    for extra_manifest in sorted(parent_root_manifests, key=lambda path: (path.count("/"), path)):
        evaluate_extra(extra_manifest, parent_root_manifests[extra_manifest])

    # For any other nested manifest (e.g. a test fixture or unmentioned excluded crate), skip
    # `cargo metadata` and select only Cargo claimants/owners when a changed file lies under it.
    unadmitted_cargo = [name for name in lanes if name in cargo_owner_lanes and name not in admitted_set]
    if unadmitted_cargo:
        for other_manifest in all_manifests:
            if other_manifest in covered_manifests:
                continue
            other_dir = _manifest_dir(other_manifest)
            hits = sorted(path for path in changed if within(path, other_dir))
            if hits:
                reason = f"unmapped Cargo manifest input: {hits[0]} (under {other_manifest})"
                for name in unadmitted_cargo:
                    bucket = reasons.setdefault(name, [])
                    if reason not in bucket:
                        bucket.append(reason)
    return reasons
