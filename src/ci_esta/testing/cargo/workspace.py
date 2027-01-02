"""Cargo workspace metadata loader: target roots, binary_ids, and non-transitive dev-deps."""

from __future__ import annotations

import os
import posixpath
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import ConfigDict
from pydantic.alias_generators import to_camel

from ci_esta.testing.cargo_targets import cargo_metadata_json, extract_package_targets
from ci_esta.testing.native.models import JsonContract
from ci_esta.testing.native.runner import repository_path

TargetKind = Literal["lib", "proc-macro", "bin", "test", "example", "bench"]


class CargoTarget(JsonContract):
    """One Cargo build/test target keyed by its repository-relative root file (Invariant I1)."""

    model_config = ConfigDict(frozen=True, alias_generator=to_camel, populate_by_name=True)

    file: str
    package: str
    kind: TargetKind
    name: str
    binary_id: str
    test: bool
    doctest: bool
    package_root: str


class CargoPackage(JsonContract):
    """One in-repository Cargo package (workspace member or local path dependency)."""

    model_config = ConfigDict(frozen=True, alias_generator=to_camel, populate_by_name=True)

    name: str
    package_root: str
    manifest_path: str
    normal_deps: tuple[str, ...] = ()
    dev_deps: tuple[str, ...] = ()
    build_script: str | None = None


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


def _in_repo(repo: Path, path: Path) -> str | None:
    rel = repository_path(path, repo)
    if rel == ".." or rel.startswith("../"):
        return None
    return rel


def _load_external_path_package(
    repo: Path,
    pkg_dir: Path,
    packages_by_root: dict[str, CargoPackage],
    packages_by_name: dict[str, CargoPackage],
    visiting: set[str],
) -> CargoPackage | None:
    """Discover an in-repo path dependency outside `[workspace].members` via `cargo metadata`."""
    pkg_root = _in_repo(repo, pkg_dir)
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
    _, build_script = extract_package_targets(repo, raw_pkg, pkg_root=pkg_root, allow_outside=True)
    normal_deps: set[str] = set()
    for dep in raw_pkg.get("dependencies") or ():
        if not isinstance(dep, dict) or not isinstance(dep.get("path"), str):
            continue
        if dep.get("kind") == "dev":
            continue
        dep_dir = Path(str(dep["path"])).resolve()
        dep_root = _in_repo(repo, dep_dir)
        if dep_root is None:
            continue
        dep_pkg = packages_by_root.get(dep_root) or _load_external_path_package(
            repo, dep_dir, packages_by_root, packages_by_name, visiting
        )
        if dep_pkg is not None:
            normal_deps.add(dep_pkg.name)

    pkg = CargoPackage(
        name=pkg_name,
        package_root=pkg_root,
        manifest_path=f"{pkg_root}/Cargo.toml" if pkg_root != "." else "Cargo.toml",
        normal_deps=tuple(sorted(normal_deps)),
        dev_deps=(),
        build_script=build_script,
    )
    packages_by_root[pkg_root] = pkg
    packages_by_name[pkg_name] = pkg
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
        for dep in raw_pkg.get("dependencies") or ():
            if not isinstance(dep, dict) or not isinstance(dep.get("path"), str):
                continue
            dep_dir = Path(str(dep["path"])).resolve()
            dep_root = _in_repo(repo, dep_dir)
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
        updated = current.model_copy(
            update={"normal_deps": tuple(sorted(normal_deps)), "dev_deps": tuple(sorted(dev_deps))}
        )
        packages_by_name[pkg_name] = updated
        packages_by_root[current.package_root] = updated


def load_workspace(repo: Path, *, manifest_path: str = "Cargo.toml") -> CargoWorkspace:
    """Load Cargo workspace metadata offline without mutating `Cargo.lock`."""
    resolved_repo = repo.resolve()
    manifest = (resolved_repo / manifest_path).resolve()
    if not manifest.is_file():
        raise FileNotFoundError(f"Cargo manifest not found: {manifest_path}")
    metadata = cargo_metadata_json(resolved_repo, None if manifest_path == "Cargo.toml" else manifest)
    ws_root = _in_repo(resolved_repo, Path(str(metadata["workspace_root"]))) or "."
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
        pkg_root = _in_repo(resolved_repo, pkg_manifest.parent)
        rel_manifest = _in_repo(resolved_repo, pkg_manifest)
        if pkg_root is None or rel_manifest is None:
            raise ValueError(f"Workspace member {raw_pkg.get('name')!r} lies outside repository")
        raw_targets, build_script = extract_package_targets(resolved_repo, raw_pkg, pkg_root=pkg_root)
        all_targets.extend(
            CargoTarget(
                file=t.file,
                package=t.package,
                kind=t.kind,  # type: ignore[arg-type]
                name=t.name,
                binary_id=t.binary_id,
                test=t.test,
                doctest=t.doctest,
                package_root=t.package_root,
            )
            for t in raw_targets
        )
        pkg = CargoPackage(
            name=str(raw_pkg["name"]),
            package_root=pkg_root,
            manifest_path=rel_manifest,
            build_script=build_script,
        )
        packages_by_name[pkg.name] = pkg
        packages_by_root[pkg_root] = pkg

    _collect_member_dependencies(resolved_repo, raw_members, packages_by_root, packages_by_name)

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
    if collisions:
        details = "; ".join(f"{path} ({', '.join(ids)})" for path, ids in sorted(collisions.items()))
        raise ValueError(f"Multiple Cargo test targets share the same source file: {details}")

    binary_to_file = {target.binary_id: target.file for target in sorted_targets}
    return CargoWorkspace(
        repo=resolved_repo,
        manifest_path=posixpath.normpath(manifest_path.replace("\\", "/")),
        workspace_root=ws_root,
        target_directory=target_dir,
        packages=dict(sorted(packages_by_name.items())),
        workspace_members=tuple(sorted(str(pkg["name"]) for pkg in raw_members)),
        targets=sorted_targets,
        test_targets=test_targets,
        doctest_targets=doctest_targets,
        binary_to_file=binary_to_file,
        file_to_target=file_to_target,
    )
