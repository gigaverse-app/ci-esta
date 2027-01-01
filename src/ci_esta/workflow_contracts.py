"""Canonical GitHub Actions workflow contracts shared across adoption, policy, and observability.

Single source of truth for:
- CI-esta action and reusable-workflow target matching (remote and local ``./`` paths),
- GitHub Actions effective job permission evaluation (job ``permissions:`` replaces workflow ``permissions:``),
- The ``PR evidence #<number> head <sha>`` ownership marker contract.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

CI_ESTA_REPO = "gigaverse-app/ci-esta"

#: Workflow YAML template for the PR ownership marker step emitted by PR runs.
PR_EVIDENCE_STEP_TEMPLATE = (
    "PR evidence #${{ github.event.pull_request.number }} "
    "head ${{ github.event.pull_request.head.sha }}"
)
#: Regex matching the workflow YAML expression form of the PR ownership marker step.
PR_EVIDENCE_STEP_EXPRESSION_PATTERN = re.compile(
    r"PR evidence #\$\{\{\s*github\.event\.pull_request\.number\s*\}\}"
    r"\s+head\s+\$\{\{\s*github\.event\.pull_request\.head\.sha\s*\}\}"
)
#: Regex matching the rendered runtime step name recorded in the GitHub Jobs API.
PR_EVIDENCE_STEP_RUNTIME_PATTERN = re.compile(
    r"PR evidence #([1-9][0-9]*) head ([0-9a-fA-F]{40})"
)

_PERMISSION_RANK: dict[str, int] = {
    "none": 0,
    "read": 1,
    "write": 2,
}
_SHORTHAND_RANK: dict[str, int] = {
    "read-all": 1,
    "write-all": 2,
}


def format_pr_evidence_marker(pull_request_number: int, head_sha: str) -> str:
    """Format the concrete runtime step name for a PR ownership marker."""
    return f"PR evidence #{pull_request_number} head {head_sha}"


def _normalize_uses_target(uses: object) -> str | None:
    if not isinstance(uses, str):
        return None
    target = uses.split("@", 1)[0].rstrip("/").lower()
    return target or None


def is_ci_esta_action(uses: object, action_name: str) -> bool:
    """True when ``uses:`` invokes a CI-esta composite action (remote or local ``./`` path)."""
    target = _normalize_uses_target(uses)
    if target is None:
        return False
    suffix = f"/actions/{action_name.lower()}"
    return (
        target == f"{CI_ESTA_REPO}{suffix}"
        or target == f".{suffix}"
        or (target.startswith("./") and target.endswith(suffix))
    )


def is_ci_esta_workflow(uses: object, workflow_file: str) -> bool:
    """True when ``uses:`` invokes a CI-esta reusable workflow (remote or local ``./`` path)."""
    target = _normalize_uses_target(uses)
    if target is None:
        return False
    suffix = f"/.github/workflows/{workflow_file.lower()}"
    return target == f"{CI_ESTA_REPO}{suffix}" or target == f".{suffix}"


def is_ci_observability_call(uses: object) -> bool:
    """True when ``uses:`` invokes CI-esta's observability action or reusable report workflow."""
    return is_ci_esta_action(uses, "ci-observability") or is_ci_esta_workflow(uses, "report.yml")


def missing_job_permissions(
    workflow: Mapping[object, object],
    job: Mapping[object, object],
    required_scopes: Mapping[str, str],
    *,
    default_grants_all: bool = False,
) -> list[tuple[str, str]]:
    """Return ``[(scope, required_level), ...]`` missing from a job's effective GitHub Actions permissions.

    ENFORCEMENT: GitHub Actions job-level ``permissions:`` completely replaces workflow-level
    ``permissions:`` (including an empty ``permissions: {}``). When neither workflow nor job sets
    ``permissions:``, ``default_grants_all=True`` treats repository default token permissions as
    sufficient, whereas ``default_grants_all=False`` requires explicit grants.
    """
    if "permissions" in job:
        effective = job["permissions"]
    elif "permissions" in workflow:
        effective = workflow["permissions"]
    else:
        return [] if default_grants_all else list(required_scopes.items())

    if isinstance(effective, str):
        granted_rank = _SHORTHAND_RANK.get(effective.strip().lower(), 0)
        return [
            (scope, level)
            for scope, level in required_scopes.items()
            if granted_rank < _PERMISSION_RANK[level]
        ]

    if isinstance(effective, Mapping):
        missing: list[tuple[str, str]] = []
        for scope, level in required_scopes.items():
            raw_granted = str(effective.get(scope, "")).strip().lower()
            if _PERMISSION_RANK.get(raw_granted, 0) < _PERMISSION_RANK[level]:
                missing.append((scope, level))
        return missing

    return list(required_scopes.items())
