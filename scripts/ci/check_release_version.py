"""Verify package version consistency across pyproject.toml, uv.lock, manifest, and optional tag ref."""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
import tomllib
from pathlib import Path
from typing import Callable

STABLE_SEMVER = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
ROOT_SOURCES = ({"editable": "."}, {"virtual": "."})
RELEASE_VERSION_MODULE = Path(__file__).resolve().parents[2] / "actions" / "resolve-lane-evidence" / "release_version.py"


def _load_normalized_name() -> Callable[[str], str]:
    """Reuse the canonical PEP 503 normalizer owned by release_version.py (stdlib-only)."""
    spec = importlib.util.spec_from_file_location("_ci_esta_release_version", RELEASE_VERSION_MODULE)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load release_version helper from {RELEASE_VERSION_MODULE}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.normalized_name


_normalize_package_name = _load_normalized_name()


def verify_release_version(
    root: Path,
    *,
    ref: str | None = None,
    require_manifest: bool = False,
) -> str:
    """Validate version consistency in ``root`` and return the verified project version.

    INVARIANT: ``pyproject.toml`` ``[project].version`` matches the single root package
    entry in ``uv.lock``, matches ``.release-please-manifest.json`` for stable SemVer
    (or whenever ``require_manifest`` is set), and matches ``refs/tags/v<version>`` when
    ``ref`` is supplied.
    """
    pyproject_path = root / "pyproject.toml"
    lock_path = root / "uv.lock"
    manifest_path = root / ".release-please-manifest.json"

    project = tomllib.loads(pyproject_path.read_text(encoding="utf-8")).get("project")
    if not isinstance(project, dict):
        raise ValueError("pyproject.toml is missing [project]")
    name = project.get("name")
    version = project.get("version")
    if not isinstance(name, str) or not isinstance(version, str) or not version.strip():
        raise ValueError("pyproject.toml [project] must define non-empty string name and version")
    root_name = _normalize_package_name(name)

    lock = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    packages = lock.get("package")
    if not isinstance(packages, list):
        raise ValueError("uv.lock is missing [[package]] entries")
    root_matches = [
        pkg
        for pkg in packages
        if isinstance(pkg, dict)
        and isinstance(pkg.get("name"), str)
        and _normalize_package_name(pkg["name"]) == root_name
    ]
    if len(root_matches) != 1:
        raise ValueError(f"uv.lock must contain exactly one entry for {root_name!r}, found {len(root_matches)}")
    root_package = root_matches[0]
    if root_package.get("source") not in ROOT_SOURCES:
        raise ValueError(f"uv.lock entry for {root_name!r} must use a root editable or virtual source")
    if root_package.get("version") != version:
        raise ValueError(
            f"Version mismatch: pyproject.toml has {version!r} but uv.lock has {root_package.get('version')!r}"
        )

    is_stable = bool(STABLE_SEMVER.fullmatch(version))
    if require_manifest or (is_stable and manifest_path.is_file()):
        if not manifest_path.is_file():
            raise ValueError("Missing .release-please-manifest.json")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or manifest.get(".") != version:
            raise ValueError(
                f"Version mismatch: pyproject.toml has {version!r} but .release-please-manifest.json has "
                f"{manifest.get('.') if isinstance(manifest, dict) else manifest!r}"
            )

    if ref is not None:
        expected_ref = f"refs/tags/v{version}"
        if ref != expected_ref:
            raise ValueError(f"Run publishing from the version-matching tag {expected_ref!r}, got {ref!r}")

    return version


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path("."), help="Repository root containing pyproject.toml")
    parser.add_argument("--ref", default=None, help="Git ref that must equal refs/tags/v<version>")
    parser.add_argument(
        "--require-manifest",
        action="store_true",
        help="Require .release-please-manifest.json to exist and match pyproject.toml",
    )
    args = parser.parse_args(argv)
    try:
        version = verify_release_version(args.root, ref=args.ref, require_manifest=args.require_manifest)
    except (OSError, ValueError, KeyError, tomllib.TOMLDecodeError, json.JSONDecodeError) as error:
        print(f"Release version check failed: {error}", file=sys.stderr)
        return 1
    print(f"Verified consistent release version {version}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
