"""Stdlib-only Cargo metadata and target-to-binary_id parsing shared by workspace and JUnit dialect."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from ci_esta.testing.repo_paths import in_repository_path

_LIB_KINDS = frozenset({"lib", "rlib", "dylib", "cdylib", "staticlib"})
_SKIP_MANIFEST_DIRS = frozenset({".git", "target", "node_modules", ".venv", "__pycache__", ".tox"})
CARGO_ENVIRONMENT_NAMES: tuple[str, ...] = (
    "Cargo.toml",
    "Cargo.lock",
    "rust-toolchain",
    "rust-toolchain.toml",
    ".cargo/config.toml",
    ".cargo/config",
    ".config/nextest.toml",
)
# Optional toolchain (`+nightly`, `+1.82.0`, `+${{ matrix.rust }}`) and global Cargo flags
# (`-q`, `-v`, `--locked`, `--offline`, `--frozen`, `--color always`, `--config ...`) before the subcommand.
_CARGO_TOOLCHAIN = r"(?:\+(?:\$\{\{[^}]*\}\}|\S+)\s+)?"
_CARGO_PRE_FLAG = (
    r"(?:(?:--color|--config|-C|-Z)(?:=|\s+)\S+\s+"
    r"|--(?:locked|offline|frozen|quiet|verbose)\s+"
    r"|-[qv]+\s+)"
)
_CARGO_PREFIX = rf"cargo\s+{_CARGO_TOOLCHAIN}(?:{_CARGO_PRE_FLAG})*"
#: Classify after checking CARGO_TEST_COMMAND so aliases that run tests retain their test semantics.
CARGO_SUBCOMMAND = re.compile(rf"(?:^|[\s;&|(]){_CARGO_PREFIX}([\w][\w-]*)")
CARGO_NO_SOURCE = frozenset({
    "install", "binstall", "uninstall", "fetch", "login", "logout", "metadata", "clean", "version", "help",
})
CARGO_COMPILE = frozenset({"check", "clippy", "doc", "build", "fmt", "rustc", "rustdoc"})
#: Plain `cargo test` invocations (excluding `--doc`, which nextest does not replace).
CARGO_TEST = re.compile(rf"\b{_CARGO_PREFIX}test\b(?![^;&|\n]*--doc(?:\s|$))")
#: `cargo nextest` invocations.
CARGO_NEXTEST = re.compile(rf"\b{_CARGO_PREFIX}nextest\b")
#: Cargo commands that execute tests (including `--doc`), used for zero-config lane inference.
CARGO_TEST_COMMAND = re.compile(
    rf"(?:^|[\s;&|(]){_CARGO_PREFIX}"
    r"(?:test|t|nextest\s+(?:run|r)|llvm-cov(?:\s+nextest)?|insta\s+test"
    r"|miri\s+test|careful\s+test"
    r"|hack\b[^;&|\n]*?\b(?:test|nextest\s+(?:run|r)))"
    r"(?![\w:-])"
)
TargetKind = Literal["lib", "proc-macro", "bin", "test", "example", "bench"]


@dataclass(frozen=True)
class CargoTarget:
    """One parsed Cargo target with repository-relative root file and nextest `binary_id` (I1)."""

    file: str
    package: str
    kind: TargetKind
    name: str
    binary_id: str
    test: bool
    doctest: bool
    package_root: str


def normalize_cargo_target_kind(kinds: Sequence[str]) -> TargetKind | None:
    """Normalize Cargo metadata target `kind` list to a canonical single kind, skipping build scripts."""
    kind_set = set(kinds)
    if "custom-build" in kind_set:
        return None
    if "proc-macro" in kind_set:
        return "proc-macro"
    if kind_set & _LIB_KINDS:
        return "lib"
    for kind in ("test", "bin", "example", "bench"):
        if kind in kind_set:
            return kind  # type: ignore[return-value]
    return None


def cargo_binary_id(package_name: str, kind: str, target_name: str) -> str:
    """Compute the exact `cargo-nextest` `binary_id` for a Cargo target."""
    if kind in {"lib", "proc-macro"}:
        return package_name
    if kind == "test":
        return f"{package_name}::{target_name}"
    if kind in {"bin", "example", "bench"}:
        return f"{package_name}::{kind}/{target_name}"
    raise ValueError(f"Unsupported Cargo target kind: {kind!r}")


def cargo_metadata_json(repo: Path, manifest_path: Path | None = None) -> dict[str, object]:
    """Run `cargo metadata --format-version 1 --no-deps --offline`, never mutating `Cargo.lock`."""
    manifest_args = ["--manifest-path", str(manifest_path)] if manifest_path is not None else []
    base_cmd = ["cargo", "metadata", "--format-version", "1", "--no-deps", *manifest_args]
    result = subprocess.run([*base_cmd, "--offline"], cwd=repo, capture_output=True, text=True)
    if result.returncode != 0:
        lock_dir = manifest_path.parent if manifest_path is not None else repo
        locked = ["--locked"] if (lock_dir / "Cargo.lock").is_file() else []
        result = subprocess.run([*base_cmd, *locked], cwd=repo, capture_output=True, text=True)
    if result.returncode != 0:
        raise subprocess.CalledProcessError(result.returncode, result.args, result.stdout, result.stderr)
    return json.loads(result.stdout)


def extract_package_targets(
    repo: Path,
    raw_package: Mapping[str, object],
    *,
    pkg_root: str | None = None,
    allow_outside: bool = False,
) -> tuple[list[CargoTarget], str | None]:
    """Parse one `cargo metadata` package entry into normalized targets and optional build script."""
    pkg_name = raw_package.get("name")
    raw_targets = raw_package.get("targets")
    if not isinstance(pkg_name, str) or not isinstance(raw_targets, list):
        return [], None
    resolved_pkg_root = pkg_root
    if resolved_pkg_root is None and isinstance(raw_package.get("manifest_path"), str):
        resolved_pkg_root = in_repository_path(Path(str(raw_package["manifest_path"])).parent, repo) or "."
    resolved_pkg_root = resolved_pkg_root or "."

    targets: list[CargoTarget] = []
    build_script: str | None = None
    for raw_target in raw_targets:
        if not isinstance(raw_target, dict):
            continue
        raw_kinds = raw_target.get("kind") or ()
        src_path = raw_target.get("src_path")
        if not isinstance(src_path, str):
            continue
        if "custom-build" in raw_kinds:
            build_script = in_repository_path(Path(src_path), repo)
            continue
        kind = normalize_cargo_target_kind(raw_kinds)
        target_name = raw_target.get("name")
        if kind is None or not isinstance(target_name, str):
            continue
        rel_file = in_repository_path(Path(src_path), repo)
        if rel_file is None:
            if allow_outside:
                continue
            raise ValueError(f"Cargo target {target_name!r} in {pkg_name!r} lies outside repository")
        targets.append(
            CargoTarget(
                file=rel_file,
                package=pkg_name,
                kind=kind,
                name=target_name,
                binary_id=cargo_binary_id(pkg_name, kind, target_name),
                test=bool(raw_target.get("test", False)),
                doctest=bool(raw_target.get("doctest", False)),
                package_root=resolved_pkg_root,
            )
        )
    return targets, build_script


def workspace_owns_member(workspace_doc: Mapping[str, object], rel_member: str) -> bool:
    """Whether a `[workspace]` table includes `rel_member` (neither excluded nor omitted from `members`)."""
    workspace = workspace_doc.get("workspace")
    if not isinstance(workspace, dict):
        return False
    clean = rel_member.strip("/")
    exclude = workspace.get("exclude")
    if isinstance(exclude, list):
        for pattern in exclude:
            if isinstance(pattern, str):
                norm = pattern.strip("/")
                if fnmatch.fnmatchcase(clean, norm) or clean == norm or clean.startswith(f"{norm}/"):
                    return False
    members = workspace.get("members")
    if isinstance(members, list):
        return any(
            isinstance(pattern, str) and fnmatch.fnmatchcase(clean, pattern.strip("/"))
            for pattern in members
        )
    return True


def discover_cargo_manifests(repo: Path) -> tuple[Path, ...]:
    """Return root `Cargo.toml` if present, else top-level nested Cargo manifests at any depth."""
    root_manifest = repo / "Cargo.toml"
    if root_manifest.is_file():
        return (root_manifest,)
    found: list[Path] = []
    for current_root, dirnames, filenames in os.walk(repo):
        dirnames[:] = sorted(
            name for name in dirnames if name not in _SKIP_MANIFEST_DIRS and not name.startswith(".")
        )
        if current_root == str(repo):
            continue
        if "Cargo.toml" in filenames:
            found.append(Path(current_root) / "Cargo.toml")
            # Stop descending into member crates of this nested workspace.
            dirnames.clear()
    return tuple(sorted(found))
