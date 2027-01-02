"""Shared YAML loading using libyaml's CSafeLoader when available."""

from __future__ import annotations

from typing import Any

import yaml

_SAFE_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def safe_load_yaml(stream: str | bytes) -> Any:
    """Parse YAML 1.1 safely, preferring PyYAML's libyaml CSafeLoader when available."""
    try:
        return yaml.load(stream, Loader=_SAFE_LOADER)
    except UnicodeEncodeError:
        # CSafeLoader encodes Python str to UTF-8 and rejects lone surrogates from surrogateescape;
        # fall back to SafeLoader so callers receive yaml.YAMLError just like yaml.safe_load.
        return yaml.load(stream, Loader=yaml.SafeLoader)
