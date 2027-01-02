"""Shared YAML loading using libyaml's CSafeLoader when available."""

from __future__ import annotations

from typing import Any

import yaml

_SAFE_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def safe_load_yaml(stream: str | bytes) -> Any:
    """Parse YAML 1.1 safely, preferring PyYAML's libyaml CSafeLoader when available."""
    if _SAFE_LOADER is yaml.SafeLoader:
        return yaml.load(stream, Loader=yaml.SafeLoader)
    try:
        return yaml.load(stream, Loader=_SAFE_LOADER)
    except (UnicodeEncodeError, yaml.YAMLError):
        # CSafeLoader rejects lone surrogates (UnicodeEncodeError) and some YAML 1.1 shorthand
        # such as `on: {pull_request:, push:}` (ScannerError) that SafeLoader accepts; retrying
        # with SafeLoader preserves acceptance and error wording on failing inputs.
        return yaml.load(stream, Loader=yaml.SafeLoader)
