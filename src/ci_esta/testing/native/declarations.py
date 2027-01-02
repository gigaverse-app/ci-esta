"""Shared rendering and exit-code policy for `<runner>-declarations` audits."""

from __future__ import annotations

import json
import posixpath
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


def render_declaration_scaffold(
    audit: DeclarationAudit,
    undeclared_details: Mapping[str, Sequence[str]] | None = None,
) -> str:
    """Render conservative `inputs: ["//**"]` `.gv-dependencies.yaml` templates grouped by directory.

    Never emits `inputs: []`: every scaffolded reader stays conservative until reviewed and narrowed.
    """
    if not audit.undeclared:
        return "# Declarations are complete: no undeclared readers to scaffold."

    by_dir: dict[str, list[str]] = {}
    for path in audit.undeclared:
        directory = posixpath.dirname(path)
        by_dir.setdefault(directory, []).append(path)

    documents: list[str] = []
    for directory in sorted(by_dir):
        manifest = f"{directory}/.gv-dependencies.yaml" if directory else ".gv-dependencies.yaml"
        lines = [f"# {manifest}", "dependencies:"]
        for path in by_dir[directory]:
            reader = json.dumps(posixpath.basename(path))
            details = [
                " ".join(detail.splitlines()).strip()
                for detail in (undeclared_details.get(path, ()) if undeclared_details else ())
                if detail.strip()
            ]
            if details:
                lines.append(f"  - readers: [{reader}]   # {details[0]}")
                for extra in details[1:]:
                    lines.append(f"    # {extra}")
            else:
                lines.append(f"  - readers: [{reader}]")
            lines.extend([
                '    inputs: ["//**"]',
                "    kind: content",
                '    reason: "TODO: narrow to the files this reader opens"',
            ])
        documents.append("\n".join(lines))
    return "\n---\n".join(documents)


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
