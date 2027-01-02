"""Cargo workspace metadata loader: target roots, binary_ids, and non-transitive dev-deps."""

from __future__ import annotations

import os
import posixpath
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

from pydantic import ConfigDict
from pydantic.alias_generators import to_camel

from ci_esta.git import tracked_files
from ci_esta.testing.cargo_targets import (
    CargoTarget as CargoTarget,
)
from ci_esta.testing.cargo_targets import (
    TargetKind as TargetKind,
)
from ci_esta.testing.cargo_targets import (
    cargo_metadata_json,
    extract_package_targets,
)
from ci_esta.testing.native.models import JsonContract
from ci_esta.testing.repo_paths import in_repository_path


class CargoPackage(JsonContract):
    """One in-repository Cargo package (workspace member or local path dependency)."""

    model_config = ConfigDict(frozen=True, alias_generator=to_camel, populate_by_name=True)

    name: str
    package_root: str
    manifest_path: str
    normal_deps: tuple[str, ...] = ()
    dev_deps: tuple[str, ...] = ()
    # Build dependencies also remain normal edges for transitive package selection.
    build_deps: tuple[str, ...] = ()
    build_script: str | None = None
    proc_macro: bool = False


@dataclass(frozen=True)
class CargoWorkspace:
    """Resolved Cargo workspace inventory with deterministic `binary_id <-> file` maps."""

    repo: Path
    manifest_path: str
    workspace_root: str
    target_directory: Path
    packages: dict[str, CargoPackage]
    workspace_members: tuple[str, ...]
    targets: tuple[CargoTarget, ...]
    test_targets: tuple[CargoTarget, ...]
    doctest_targets: tuple[CargoTarget, ...]
    binary_to_file: dict[str, str]
    file_to_target: dict[str, CargoTarget]

    @property
    def workspace_root_path(self) -> Path:
        return (self.repo / self.workspace_root).resolve()


class AmbiguousCargoTargets(ValueError):
    """Metadata is usable for full package coverage but cannot identify individual tests."""

    def __init__(self, details: str, workspace: CargoWorkspace):
        super().__init__(f"Multiple Cargo test targets share the same source file: {details}")
        self.workspace = workspace


def _load_external_path_package(
    repo: Path,
    pkg_dir: Path,
    packages_by_root: dict[str, CargoPackage],
    packages_by_name: dict[str, CargoPackage],
    visiting: set[str],
) -> CargoPackage | None:
    """Discover an in-repo path dependency outside `[workspace].members` via `cargo metadata`."""
    pkg_root = in_repository_path(pkg_dir, repo)
    manifest = pkg_dir / "Cargo.toml"
    if pkg_root is None or not manifest.is_file():
        return None
    if pkg_root in packages_by_root:
        return packages_by_root[pkg_root]
    if pkg_root in visiting:
        return None
    visiting.add(pkg_root)

    # Use cargo metadata so target-specific `[target.'cfg(...)'.dependencies]` and
    # `dep.workspace = true` path dependencies are resolved identically to Cargo.
    metadata = cargo_metadata_json(pkg_dir, manifest)
    raw_packages = [p for p in (metadata.get("packages") or ()) if isinstance(p, dict)]
    manifest_real = os.path.realpath(manifest)
    raw_pkg = next(
        (
            p
            for p in raw_packages
            if isinstance(p.get("manifest_path"), str) and os.path.realpath(str(p["manifest_path"])) == manifest_real
        ),
        raw_packages[0] if len(raw_packages) == 1 else None,
    )
    if raw_pkg is None or not isinstance(raw_pkg.get("name"), str):
        raise ValueError(f"Could not resolve external Cargo package metadata at {manifest}")

    pkg_name = str(raw_pkg["name"])
    targets, build_script = extract_package_targets(repo, raw_pkg, pkg_root=pkg_root, allow_outside=True)
    normal_deps: set[str] = set()
    build_deps: set[str] = set()
    for dep in raw_pkg.get("dependencies") or ():
        if not isinstance(dep, dict) or not isinstance(dep.get("path"), str):
            continue
        if dep.get("kind") == "dev":
            continue
        dep_dir = Path(str(dep["path"])).resolve()
        dep_root = in_repository_path(dep_dir, repo)
        if dep_root is None:
            continue
        dep_pkg = packages_by_root.get(dep_root) or _load_external_path_package(
            repo, dep_dir, packages_by_root, packages_by_name, visiting
        )
        if dep_pkg is not None:
            normal_deps.add(dep_pkg.name)
            if dep.get("kind") == "build":
                build_deps.add(dep_pkg.name)

    node_name = pkg_name
    existing_by_name = packages_by_name.get(pkg_name)
    if existing_by_name is not None and existing_by_name.package_root != pkg_root:
        # Preserve distinct in-repo path/patch packages that share a crate name (e.g. v1 and v2 patches).
        node_name = f"{pkg_name}@{pkg_root}"

    pkg = CargoPackage(
        name=node_name,
        package_root=pkg_root,
        manifest_path=f"{pkg_root}/Cargo.toml" if pkg_root != "." else "Cargo.toml",
        normal_deps=tuple(sorted(normal_deps)),
        build_deps=tuple(sorted(build_deps)),
        proc_macro=any(t.kind == "proc-macro" for t in targets),
        build_script=build_script,
    )
    packages_by_root[pkg_root] = pkg
    packages_by_name[node_name] = pkg
    return pkg


def _collect_member_dependencies(
    repo: Path,
    raw_packages: list[dict[str, object]],
    packages_by_root: dict[str, CargoPackage],
    packages_by_name: dict[str, CargoPackage],
) -> None:
    visiting: set[str] = set()
    for raw_pkg in raw_packages:
        pkg_name = str(raw_pkg["name"])
        current = packages_by_name[pkg_name]
        normal_deps: set[str] = set()
        dev_deps: set[str] = set()
        build_deps: set[str] = set()
        for dep in raw_pkg.get("dependencies") or ():
            if not isinstance(dep, dict) or not isinstance(dep.get("path"), str):
                continue
            dep_dir = Path(str(dep["path"])).resolve()
            dep_root = in_repository_path(dep_dir, repo)
            if dep_root is None:
                continue
            dep_pkg = packages_by_root.get(dep_root) or _load_external_path_package(
                repo, dep_dir, packages_by_root, packages_by_name, visiting
            )
            if dep_pkg is None:
                continue
            if dep.get("kind") == "dev":
                dev_deps.add(dep_pkg.name)
            else:
                normal_deps.add(dep_pkg.name)
                if dep.get("kind") == "build":
                    build_deps.add(dep_pkg.name)
        updated = current.model_copy(
            update={
                "normal_deps": tuple(sorted(normal_deps)),
                "dev_deps": tuple(sorted(dev_deps)),
                "build_deps": tuple(sorted(build_deps)),
            }
        )
        packages_by_name[pkg_name] = updated
        packages_by_root[current.package_root] = updated


def _extract_patch_dirs(document: dict[str, object], base_dir: Path, *, include_paths: bool) -> list[Path]:
    """Collect relative/absolute `path` directories from `[patch.*]`, `[replace]`, and optional config `paths`."""
    dirs: list[Path] = []
    patch = document.get("patch")
    if isinstance(patch, dict):
        for entries in patch.values():
            if not isinstance(entries, dict):
                continue
            for spec in entries.values():
                if isinstance(spec, dict) and isinstance(spec.get("path"), str):
                    dirs.append((base_dir / spec["path"]).resolve())
    replace = document.get("replace")
    if isinstance(replace, dict):
        for spec in replace.values():
            if isinstance(spec, dict) and isinstance(spec.get("path"), str):
                dirs.append((base_dir / spec["path"]).resolve())
    if include_paths:
        paths = document.get("paths")
        if isinstance(paths, list):
            for entry in paths:
                if isinstance(entry, str):
                    dirs.append((base_dir / entry).resolve())
    return dirs


def _cargo_config_files(
    workspace_root_path: Path,
    repo: Path,
    member_roots: tuple[str, ...],
) -> list[Path]:
    """In-repo `.cargo/config.toml` and `.cargo/config` files reachable from workspace, members, or tracked dirs."""
    found: list[Path] = []
    seen: set[Path] = set()
    repo_resolved = repo.resolve()

    def record(candidate: Path) -> None:
        resolved = candidate.resolve()
        if resolved not in seen and candidate.is_file():
            seen.add(resolved)
            found.append(candidate)

    def walk_up(start: Path) -> None:
        current = start.resolve()
        while True:
            for name in ("config.toml", "config"):
                record(current / ".cargo" / name)
            if current == repo_resolved or not current.is_relative_to(repo_resolved) or current.parent == current:
                break
            current = current.parent

    walk_up(workspace_root_path)
    for member_root in member_roots:
        walk_up(repo_resolved if member_root == "." else repo_resolved / member_root)

    try:
        tracked = tracked_files(repo_resolved)
    except (OSError, subprocess.CalledProcessError):
        tracked = ()
    for rel in sorted(tracked):
        if rel in {".cargo/config.toml", ".cargo/config"} or rel.endswith(("/.cargo/config.toml", "/.cargo/config")):
            record(repo_resolved / rel)
    return found


def _load_patch_packages(
    repo: Path,
    candidate_dir: Path,
    packages_by_root: dict[str, CargoPackage],
    packages_by_name: dict[str, CargoPackage],
    visiting: set[str],
) -> list[CargoPackage]:
    """Load one package (or all members of a virtual sub-workspace) referenced by a Cargo patch/path override."""
    patch_root = in_repository_path(candidate_dir, repo)
    if patch_root is None:
        return []
    manifest = candidate_dir / "Cargo.toml"
    if not manifest.is_file():
        raise ValueError(f"In-repo Cargo patch/path override has no Cargo.toml at {patch_root}")
    if existing := packages_by_root.get(patch_root):
        return [existing]
    try:
        doc = tomllib.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"Invalid Cargo manifest TOML for patch override at {manifest}: {exc}") from exc
    if isinstance(doc.get("package"), dict) or isinstance(doc.get("project"), dict):
        pkg = _load_external_path_package(repo, candidate_dir, packages_by_root, packages_by_name, visiting)
        if pkg is None:
            raise ValueError(f"Could not resolve in-repo Cargo patch package at {patch_root}")
        return [pkg]
    if isinstance(doc.get("workspace"), dict):
        metadata = cargo_metadata_json(candidate_dir, manifest)
        loaded: list[CargoPackage] = []
        for raw_pkg in metadata.get("packages") or ():
            if not isinstance(raw_pkg, dict) or not isinstance(raw_pkg.get("manifest_path"), str):
                continue
            member_dir = Path(str(raw_pkg["manifest_path"])).parent.resolve()
            pkg = _load_external_path_package(repo, member_dir, packages_by_root, packages_by_name, visiting)
            if pkg is not None:
                loaded.append(pkg)
        if not loaded:
            raise ValueError(f"In-repo Cargo patch workspace at {patch_root} resolved no packages")
        return loaded
    raise ValueError(f"Unrecognized Cargo manifest for in-repo patch override at {patch_root}")


def _collect_patch_dependencies(
    repo: Path,
    workspace_root_path: Path,
    workspace_members: tuple[str, ...],
    packages_by_root: dict[str, CargoPackage],
    packages_by_name: dict[str, CargoPackage],
) -> None:
    """Attach in-repo `[patch.*]`, `[replace]`, and `.cargo/config*` `paths` crates to every workspace member.

    `cargo metadata --no-deps` cannot show which registry crate pulls a patched crate in, so
    over-approximating each in-repo patched crate as both a normal and build dependency of every member
    (except itself) is the only sound package-level answer.
    """
    candidate_dirs: list[Path] = []
    root_manifest = workspace_root_path / "Cargo.toml"
    if root_manifest.is_file():
        try:
            root_doc = tomllib.loads(root_manifest.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"Invalid Cargo manifest TOML at {root_manifest}: {exc}") from exc
        candidate_dirs.extend(_extract_patch_dirs(root_doc, workspace_root_path, include_paths=False))
    member_roots = tuple(packages_by_name[name].package_root for name in workspace_members)
    for config_file in _cargo_config_files(workspace_root_path, repo, member_roots):
        try:
            config_doc = tomllib.loads(config_file.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            raise ValueError(f"Invalid Cargo config TOML at {config_file}: {exc}") from exc
        # Cargo resolves relative paths in `.cargo/config*.toml` against the parent of `.cargo/`.
        candidate_dirs.extend(_extract_patch_dirs(config_doc, config_file.parent.parent, include_paths=True))

    visiting: set[str] = set()
    patch_packages: dict[str, CargoPackage] = {}
    for candidate_dir in candidate_dirs:
        for pkg in _load_patch_packages(repo, candidate_dir, packages_by_root, packages_by_name, visiting):
            patch_packages[pkg.package_root] = pkg

    if not patch_packages:
        return
    for member_name in workspace_members:
        current = packages_by_name[member_name]
        extra = {
            pkg.name
            for patch_root, pkg in patch_packages.items()
            if patch_root != current.package_root
        }
        if extra:
            updated = current.model_copy(update={
                "normal_deps": tuple(sorted(set(current.normal_deps) | extra)),
                "build_deps": tuple(sorted(set(current.build_deps) | extra)),
            })
            packages_by_name[member_name] = updated
            packages_by_root[current.package_root] = updated


def load_workspace(repo: Path, *, manifest_path: str = "Cargo.toml") -> CargoWorkspace:
    """Load Cargo workspace metadata offline without mutating `Cargo.lock`."""
    resolved_repo = repo.resolve()
    manifest = (resolved_repo / manifest_path).resolve()
    if not manifest.is_file():
        raise FileNotFoundError(f"Cargo manifest not found: {manifest_path}")
    metadata = cargo_metadata_json(resolved_repo, None if manifest_path == "Cargo.toml" else manifest)
    ws_root = in_repository_path(Path(str(metadata["workspace_root"])), resolved_repo) or "."
    target_dir = Path(str(metadata["target_directory"]))
    member_ids = set(metadata.get("workspace_members") or ())
    raw_members = [
        pkg
        for pkg in (metadata.get("packages") or ())
        if isinstance(pkg, dict) and (not member_ids or pkg.get("id") in member_ids)
    ]

    packages_by_name: dict[str, CargoPackage] = {}
    packages_by_root: dict[str, CargoPackage] = {}
    all_targets: list[CargoTarget] = []
    for raw_pkg in raw_members:
        pkg_manifest = Path(str(raw_pkg["manifest_path"]))
        pkg_root = in_repository_path(pkg_manifest.parent, resolved_repo)
        rel_manifest = in_repository_path(pkg_manifest, resolved_repo)
        if pkg_root is None or rel_manifest is None:
            raise ValueError(f"Workspace member {raw_pkg.get('name')!r} lies outside repository")
        targets, build_script = extract_package_targets(resolved_repo, raw_pkg, pkg_root=pkg_root)
        all_targets.extend(targets)
        pkg = CargoPackage(
            name=str(raw_pkg["name"]),
            package_root=pkg_root,
            manifest_path=rel_manifest,
            proc_macro=any(t.kind == "proc-macro" for t in targets),
            build_script=build_script,
        )
        packages_by_name[pkg.name] = pkg
        packages_by_root[pkg_root] = pkg

    _collect_member_dependencies(resolved_repo, raw_members, packages_by_root, packages_by_name)
    workspace_members = tuple(sorted(str(pkg["name"]) for pkg in raw_members))
    ws_root_path = (resolved_repo / ws_root).resolve()
    _collect_patch_dependencies(resolved_repo, ws_root_path, workspace_members, packages_by_root, packages_by_name)

    sorted_targets = tuple(sorted(all_targets, key=lambda t: (t.file, t.binary_id)))
    test_targets = tuple(target for target in sorted_targets if target.test)
    doctest_targets = tuple(target for target in sorted_targets if target.doctest)
    # Invariant I1 enforcement: detect multi-target-per-file collisions among testable targets
    # explicitly rather than silently overwriting in binary_id <-> file maps.
    file_to_target: dict[str, CargoTarget] = {}
    collisions: dict[str, list[str]] = {}
    for target in test_targets:
        if target.file in file_to_target:
            collisions.setdefault(target.file, [file_to_target[target.file].binary_id]).append(target.binary_id)
        else:
            file_to_target[target.file] = target
    binary_to_file = {target.binary_id: target.file for target in sorted_targets}
    workspace = CargoWorkspace(
        repo=resolved_repo,
        manifest_path=posixpath.normpath(manifest_path.replace("\\", "/")),
        workspace_root=ws_root,
        target_directory=target_dir,
        packages=dict(sorted(packages_by_name.items())),
        workspace_members=workspace_members,
        targets=sorted_targets,
        test_targets=test_targets,
        doctest_targets=doctest_targets,
        binary_to_file=binary_to_file,
        file_to_target={} if collisions else file_to_target,
    )
    if collisions:
        details = "; ".join(f"{path} ({', '.join(ids)})" for path, ids in sorted(collisions.items()))
        raise AmbiguousCargoTargets(details, workspace)
    return workspace
