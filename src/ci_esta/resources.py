"""Locate canonical action assets from either a checkout or an installed wheel."""

from __future__ import annotations

import functools
import importlib.util
import sys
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
