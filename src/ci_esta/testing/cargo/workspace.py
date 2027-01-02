"""Cargo workspace metadata loader: target roots, binary_ids, and non-transitive dev-deps."""

from __future__ import annotations

import os
import posixpath
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import ConfigDict
from pydantic.alias_generators import to_camel

from ci_esta.testing.native.models import JsonContract
from ci_esta.testing.report_dialects import (
    cargo_binary_id,
    cargo_metadata_json,
    normalize_cargo_target_kind,
)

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
    binary_to_file: dict[str, str]
    file_to_target: dict[str, CargoTarget]


def _repo_relative(repo: Path, path: Path) -> str | None:
    repo_real = os.path.realpath(repo)
    target_real = os.path.realpath(path)
    rel = os.path.relpath(target_real, repo_real).replace("\\", "/")
    if rel == "..":
        return None
    if rel.startswith("../"):
        return None
    return "." if rel == "." else rel.removeprefix("./")


def _load_external_path_package(
    repo: Path,
    pkg_dir: Path,
    packages_by_root: dict[str, CargoPackage],
    packages_by_name: dict[str, CargoPackage],
    visiting: set[str],
) -> CargoPackage | None:
    """Discover an in-repo path dependency that lives outside `[workspace].members`."""
    pkg_root = _repo_relative(repo, pkg_dir)
    manifest = pkg_dir / "Cargo.toml"
    if pkg_root is None or not manifest.is_file():
        return None
    if pkg_root in packages_by_root:
        return packages_by_root[pkg_root]
    if pkg_root in visiting:
        return None
    visiting.add(pkg_root)
    doc = tomllib.loads(manifest.read_text(encoding="utf-8"))
    pkg_section = doc.get("package")
    if not isinstance(pkg_section, dict) or not isinstance(pkg_section.get("name"), str):
        return None
    pkg_name = pkg_section["name"]
    normal_deps: set[str] = set()
    for section in ("dependencies", "build-dependencies"):
        entries = doc.get(section)
        if not isinstance(entries, dict):
            continue
        for spec in entries.values():
            if not isinstance(spec, dict) or not isinstance(spec.get("path"), str):
                continue
            dep_pkg = _load_external_path_package(
                repo, (pkg_dir / spec["path"]).resolve(), packages_by_root, packages_by_name, visiting
            )
            if dep_pkg is not None:
                normal_deps.add(dep_pkg.name)
    build_script = _repo_relative(repo, pkg_dir / "build.rs") if (pkg_dir / "build.rs").is_file() else None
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


def _extract_member_targets(
    repo: Path,
    raw_package: dict[str, object],
    pkg_root: str,
) -> tuple[list[CargoTarget], str | None]:
    pkg_name = str(raw_package["name"])
    targets: list[CargoTarget] = []
    build_script: str | None = None
    for raw_target in raw_package.get("targets") or ():
        if not isinstance(raw_target, dict):
            continue
        raw_kinds = raw_target.get("kind") or ()
        if "custom-build" in raw_kinds:
            build_script = _repo_relative(repo, Path(str(raw_target["src_path"])))
            continue
        kind = normalize_cargo_target_kind(raw_kinds)
        if kind is None:
            continue
        rel_file = _repo_relative(repo, Path(str(raw_target["src_path"])))
        if rel_file is None:
            raise ValueError(f"Cargo target {raw_target.get('name')!r} in {pkg_name!r} lies outside repository")
        target_name = str(raw_target["name"])
        targets.append(
            CargoTarget(
                file=rel_file,
                package=pkg_name,
                kind=kind,  # type: ignore[arg-type]
                name=target_name,
                binary_id=cargo_binary_id(pkg_name, kind, target_name),
                test=bool(raw_target.get("test", False)),
                doctest=bool(raw_target.get("doctest", False)),
                package_root=pkg_root,
            )
        )
    return targets, build_script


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
            dep_dir = Path(dep["path"]).resolve()
            dep_root = _repo_relative(repo, dep_dir)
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
    ws_root = _repo_relative(resolved_repo, Path(str(metadata["workspace_root"]))) or "."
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
        pkg_root = _repo_relative(resolved_repo, pkg_manifest.parent)
        rel_manifest = _repo_relative(resolved_repo, pkg_manifest)
        if pkg_root is None or rel_manifest is None:
            raise ValueError(f"Workspace member {raw_pkg.get('name')!r} lies outside repository")
        targets, build_script = _extract_member_targets(resolved_repo, raw_pkg, pkg_root)
        all_targets.extend(targets)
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
        binary_to_file=binary_to_file,
        file_to_target=file_to_target,
    )
