"""`ci-esta bun-declarations`: what to declare, delete and merge, listed together in one run."""

import shutil
from pathlib import Path

from ci_esta.git import tracked_files
from ci_esta.testing.bun.discovery import test_files
from ci_esta.testing.bun.graph import audit_declarations, test_preloads
from ci_esta.testing.native.declarations import GUIDE, emit_declaration_audit
from ci_esta.testing.native.declarations import render_declaration_audit as render

__all__ = ["GUIDE", "render", "report"]


def report(repo: Path, roots: list[str], bun: str, as_json: bool, strict: bool = False) -> int:
    """Exit 2 while a reachable reader is undeclared: selection cannot narrow until it is.

    `strict` also fails (exit 1) on unreached or ungrouped declarations, so CI keeps them tidy.
    """
    files = set(tracked_files(repo))
    tests = set(test_files(tracked_files(repo, *roots) if roots else files))
    entries = sorted(tests | set(test_preloads(repo, files)))
    audit = audit_declarations(repo, entries, shutil.which(bun) or bun, files)
    return emit_declaration_audit(audit, as_json=as_json, strict=strict)
