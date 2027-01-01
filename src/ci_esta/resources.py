"""Locate canonical action assets from either a checkout or an installed wheel."""

from __future__ import annotations

import functools
import importlib.util
import json
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from types import ModuleType


def source_root() -> Path:
    """Return the read-only root containing the distributed Actions and helper scripts."""
    package = Path(__file__).resolve().parent
    bundled = package / "_resources"
    if bundled.is_dir():
        return bundled
    checkout = package.parents[1]
    if (checkout / "actions").is_dir():
        return checkout
    raise FileNotFoundError("CI-esta action resources are missing; reinstall the package")


@functools.lru_cache(maxsize=1)
def load_per_lane_inputs() -> ModuleType:
    """Load the canonical ``actions/resolve-lane-evidence/per_lane_inputs.py`` module."""
    module_path = source_root() / "actions" / "resolve-lane-evidence" / "per_lane_inputs.py"
    if not module_path.is_file():
        raise FileNotFoundError(f"per-lane inputs helper not found at {module_path}")
    module_name = "_ci_esta_per_lane_inputs"
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load canonical per-lane validator from {module_path}")
    module = importlib.util.module_from_spec(spec)
    action_dir = str(module_path.resolve().parent)
    added_path = action_dir not in sys.path
    if added_path:
        sys.path.insert(0, action_dir)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    finally:
        if added_path and action_dir in sys.path:
            sys.path.remove(action_dir)
    return module


def validate_input_paths(raw: object, *, label: str = "input-paths") -> tuple[str, ...]:
    """Parse and normalize a JSON array (or list) of ``resolve-lane-evidence`` path patterns."""
    if isinstance(raw, str):
        if not raw.strip():
            return ()
        try:
            decoded: object = json.loads(raw)
        except json.JSONDecodeError as error:
            raise ValueError(f"invalid JSON in {label}: {error.msg}") from error
    else:
        decoded = raw
    if not isinstance(decoded, list):
        raise ValueError(f"{label} must be a JSON array of path patterns")
    per_lane = load_per_lane_inputs()
    return tuple(sorted({per_lane.validate_pattern(item, allow_globs=True) for item in decoded}))


def parse_lanes_mapping(
    raw: str | Mapping[object, object],
    *,
    key_pattern: re.Pattern[str] | None = None,
    require_distinct_jobs: bool = False,
) -> dict[str, str]:
    """Parse and validate a ``--lanes`` mapping of lane keys to GitHub job display names."""
    if isinstance(raw, str):
        try:
            decoded: object = json.loads(raw)
        except json.JSONDecodeError as error:
            raise ValueError(f"invalid JSON in --lanes: {error.msg}") from error
        if not isinstance(decoded, dict):
            raise ValueError("--lanes must be a non-empty JSON object mapping lane keys to job names")
        mapping: Mapping[object, object] = decoded
    else:
        mapping = raw
    if not mapping:
        raise ValueError("--lanes must be a non-empty JSON object mapping lane keys to job names")
    parsed: dict[str, str] = {}
    seen_jobs: dict[str, str] = {}
    for key, value in mapping.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("--lanes keys must be non-empty strings")
        if key_pattern is not None and not key_pattern.fullmatch(key):
            raise ValueError(
                "--lanes must be a non-empty JSON object mapping valid job IDs to exact job display names"
            )
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"--lanes.{key} must be a non-empty GitHub job display name")
        if require_distinct_jobs and value in seen_jobs:
            raise ValueError(
                f"--lanes maps both '{seen_jobs[value]}' and '{key}' to job '{value}'; job names must be distinct"
            )
        seen_jobs[value] = key
        parsed[key] = value
    return parsed
