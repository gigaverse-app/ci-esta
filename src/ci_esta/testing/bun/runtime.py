"""Detect which repository file pins Bun's version for `oven-sh/setup-bun`."""

from __future__ import annotations

import re
from pathlib import Path

#: Version files `oven-sh/setup-bun` reads, in the order a repository is likely to pin with.
VERSION_FILES = {
    ".bun-version": None,
    ".tool-versions": re.compile(r"^bun\s", re.MULTILINE),
    "package.json": re.compile(r'"packageManager"\s*:\s*"bun@'),
}


def version_file(repo: Path) -> str:
    """The file that pins Bun's version, or "" for the latest Bun."""
    for name, pin in VERSION_FILES.items():
        path = repo / name
        if path.is_file() and (pin is None or pin.search(path.read_text(encoding="utf-8", errors="replace"))):
            return name
    return ""
