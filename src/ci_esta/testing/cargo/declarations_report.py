"""`ci-esta cargo-declarations`: what to declare, delete and merge, listed together in one run."""

from __future__ import annotations

from pathlib import Path

from ci_esta.testing.cargo.graph import _inspect_cargo_declarations
from ci_esta.testing.native.declarations import emit_declaration_audit


def report(
    repo: Path,
    manifest_path: str = "Cargo.toml",
    cargo_selective: str = "cargo-selective",
    as_json: bool = False,
    strict: bool = False,
) -> int:
    """Exit 2 while a reachable reader is undeclared: selection cannot narrow until it is.

    `strict` also fails (exit 1) on unreached or ungrouped declarations, so CI keeps them tidy.
    """
    audit, details = _inspect_cargo_declarations(
        repo,
        manifest_path=manifest_path,
        cargo_selective=cargo_selective,
    )
    return emit_declaration_audit(audit, as_json=as_json, strict=strict, undeclared_details=details)
