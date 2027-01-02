"""Shared rendering and exit-code policy for `<runner>-declarations` audits."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from ci_esta.testing.native.models import DeclarationAudit

GUIDE = "https://ci-esta.readthedocs.io/en/latest/docs/dependency-declarations/"


def render_declaration_audit(
    audit: DeclarationAudit,
    undeclared_details: Mapping[str, Sequence[str]] | None = None,
) -> str:
    sections: list[str] = []
    if audit.undeclared:
        lines: list[str] = []
        for path in audit.undeclared:
            details = undeclared_details.get(path) if undeclared_details else None
            if details:
                lines.extend(f"  {detail}" for detail in details)
            else:
                lines.append(f"  {path}")
        sections.append(
            "Undeclared readers: selection runs the full suite until each one is declared.\n"
            + "\n".join(lines)
        )
    if audit.unreached:
        sections.append(
            "Declared readers no test reaches: these declarations change no selection; delete them.\n"
            + "\n".join(f"  {path}" for path in audit.unreached)
        )
    if audit.crowded:
        sections.append(
            "Directories with several sidecars: merge each into one <directory>/.gv-dependencies.yaml.\n"
            + "\n".join(f"  {directory}/ ({len(paths)} sidecars)" for directory, paths in audit.crowded.items())
        )
    if not sections:
        return "Declarations are complete: every reachable reader is declared, reached and grouped."
    return "\n\n".join([*sections, f"Authoring rules: {GUIDE}"])


def emit_declaration_audit(
    audit: DeclarationAudit,
    *,
    as_json: bool,
    strict: bool = False,
    undeclared_details: Mapping[str, Sequence[str]] | None = None,
) -> int:
    """Exit 2 while a reachable reader is undeclared: selection cannot narrow until it is.

    `strict` also fails (exit 1) on unreached or ungrouped declarations, so CI keeps them tidy.
    """
    print(audit.model_dump_json(indent=2) if as_json else render_declaration_audit(audit, undeclared_details))
    if audit.undeclared:
        return 2
    return 1 if strict and (audit.unreached or audit.crowded) else 0
