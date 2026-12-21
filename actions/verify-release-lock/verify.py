"""Verify pyproject.toml and uv.lock offline without installing dependencies.

This helper runs with standard-library Python 3.11+ inside
``actions/verify-release-lock``. Release version progression and diff
classification remain owned by ``actions/release-scope``; this helper only:

1. Optionally validates that a supplied ``release-please-config.json`` root
   ``packages["."]["package-name"]`` matches ``pyproject.toml``
   ``[project].name`` after PEP 503 normalization (reusing the canonical
   normalizer from ``actions/resolve-lane-evidence/release_version.py``).
2. Runs ``uv lock --locked --offline --no-cache --python <python-version>``
   and confirms ``uv.lock`` is byte-for-byte unchanged and no ``.venv`` is
   created.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
import tomllib
from collections.abc import Callable, Sequence
from pathlib import Path

RELEASE_VERSION_MODULE = (
    Path(__file__).resolve().parent.parent / "resolve-lane-evidence" / "release_version.py"
)


def _load_release_version_helpers() -> tuple[
    Callable[[object], str], Callable[[list[tuple[str, object]]], dict[str, object]]
]:
    """Reuse canonical PEP 503 normalization and strict JSON helpers from release_version.py."""
    spec = importlib.util.spec_from_file_location("_ci_esta_release_version", RELEASE_VERSION_MODULE)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load release_version helper from {RELEASE_VERSION_MODULE}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.normalized_name, module._reject_duplicate_keys


_normalize_package_name, _reject_duplicate_keys = _load_release_version_helpers()


def _validate_python_version(python_version: str) -> str:
    spec = python_version.strip()
    if not spec or any(ch in spec for ch in ("\n", "\r", "\x00")) or spec.startswith("-"):
        raise ValueError(f"Invalid python-version specification: {python_version!r}")
    return spec


def _resolve_relative_file(root: Path, relative_path: str, label: str) -> Path:
    raw = relative_path.strip()
    if "\x00" in raw or "\n" in raw or "\r" in raw:
        raise ValueError(f"Invalid {label} path: {relative_path!r}")
    candidate = Path(raw)
    if candidate.is_absolute() or raw.startswith(("/", "\\")):
        raise ValueError(f"{label} must be relative to working-directory: {relative_path!r}")
    resolved_root = root.resolve()
    resolved_path = (resolved_root / candidate).resolve()
    if not resolved_path.is_relative_to(resolved_root):
        raise ValueError(f"{label} escapes working-directory: {relative_path!r}")
    if not resolved_path.is_file():
        raise ValueError(f"Missing {label}: {relative_path}")
    return resolved_path


def validate_release_please_package_name(working_directory: Path, config_relpath: str) -> str:
    """Validate release-please-config.json root package-name against pyproject.toml [project].name.

    ENFORCEMENT (I4): Only invoked when the caller explicitly supplies
    ``release-please-config``. Reuses ``release_version.py`` PEP 503
    normalization and strict duplicate-key JSON loading.
    """
    pyproject_path = working_directory / "pyproject.toml"
    pyproject_data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    project = pyproject_data.get("project")
    if not isinstance(project, dict):
        raise ValueError("pyproject.toml is missing a [project] table")
    raw_name = project.get("name")
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise ValueError("pyproject.toml [project] must define a non-empty string name")
    normalized_root = _normalize_package_name(raw_name)

    config_path = _resolve_relative_file(working_directory, config_relpath, "release-please-config")
    config_data = json.loads(
        config_path.read_text(encoding="utf-8"),
        object_pairs_hook=_reject_duplicate_keys,
    )
    if not isinstance(config_data, dict):
        raise ValueError(f"{config_relpath} must be a JSON object")
    packages = config_data.get("packages")
    if not isinstance(packages, dict):
        raise ValueError(f"{config_relpath} is missing a 'packages' object")
    root_cfg = packages.get(".")
    if not isinstance(root_cfg, dict):
        raise ValueError(f"{config_relpath} is missing a root packages['.'] object")
    cfg_pkg_name = root_cfg.get("package-name")
    if not isinstance(cfg_pkg_name, str) or not cfg_pkg_name.strip():
        raise ValueError(f"{config_relpath} packages['.'] must define a non-empty string 'package-name'")
    if _normalize_package_name(cfg_pkg_name) != normalized_root:
        raise ValueError(
            f"{config_relpath} package-name {cfg_pkg_name!r} does not match pyproject.toml [project].name {raw_name!r}"
        )
    return normalized_root


def verify_release_lock(
    working_directory: Path,
    *,
    python_version: str,
    release_please_config: str = "",
    uv_executable: str = "uv",
) -> None:
    """Verify pyproject.toml and uv.lock offline without modifying files or installing packages.

    ENFORCEMENT (I2, I3): Requires both manifests, optionally validates a
    supplied ``release-please-config`` root ``package-name``, executes
    ``uv lock --locked --offline --no-cache --python <python-version>``, and
    asserts that ``uv.lock`` stays byte-for-byte identical and no ``.venv`` is
    created.
    """
    python_spec = _validate_python_version(python_version)
    root = working_directory.resolve()
    if not root.is_dir():
        raise ValueError(f"Working directory does not exist: {working_directory}")

    pyproject_path = root / "pyproject.toml"
    lock_path = root / "uv.lock"
    for required_path in (pyproject_path, lock_path):
        if not required_path.is_file():
            raise ValueError(f"Missing required release file: {required_path.name}")

    if release_please_config.strip():
        validate_release_please_package_name(root, release_please_config)

    lock_before = hashlib.sha256(lock_path.read_bytes()).hexdigest()
    venv_path = root / ".venv"
    venv_existed = venv_path.exists()

    try:
        completed = subprocess.run(
            [
                uv_executable,
                "lock",
                "--locked",
                "--offline",
                "--no-cache",
                "--python",
                python_spec,
            ],
            cwd=root,
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except FileNotFoundError as error:
        raise ValueError(f"uv executable not found: {uv_executable}") from error
    except subprocess.TimeoutExpired as error:
        raise ValueError("uv lock --locked --offline timed out after 60s") from error

    lock_after = hashlib.sha256(lock_path.read_bytes()).hexdigest()
    if lock_after != lock_before:
        raise ValueError("uv.lock was modified during offline lock verification")
    if not venv_existed and venv_path.exists():
        raise ValueError("Offline lock verification unexpectedly created .venv")

    if completed.returncode != 0:
        detail = (completed.stderr or completed.stdout).strip()
        raise ValueError(f"uv lock --locked --offline failed (exit {completed.returncode}): {detail}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--working-directory",
        type=Path,
        default=Path(os.environ.get("VERIFY_WORKING_DIRECTORY", ".")),
        help="Project root containing pyproject.toml and uv.lock.",
    )
    parser.add_argument(
        "--python-version",
        default=os.environ.get("VERIFY_PYTHON_VERSION", ""),
        help="Explicit Python version passed to uv lock --locked --offline.",
    )
    parser.add_argument(
        "--release-please-config",
        default=os.environ.get("VERIFY_RELEASE_PLEASE_CONFIG", ""),
        help="Optional release-please-config.json path (relative to working-directory).",
    )
    parser.add_argument(
        "--uv-executable",
        default="uv",
        help="Path or command name for the uv executable.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        verify_release_lock(
            args.working_directory,
            python_version=args.python_version,
            release_please_config=args.release_please_config,
            uv_executable=args.uv_executable,
        )
    except (OSError, ValueError, KeyError, tomllib.TOMLDecodeError, json.JSONDecodeError) as error:
        print(f"Release lock verification failed: {error}", file=sys.stderr)
        return 1
    suffix = f" and {args.release_please_config.strip()} package-name" if args.release_please_config.strip() else ""
    print(f"Verified uv.lock offline with Python {args.python_version.strip()}{suffix}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
