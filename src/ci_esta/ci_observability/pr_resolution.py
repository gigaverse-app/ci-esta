"""Automatic pull-request resolution and sticky publication diagnostics for CI observability."""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from ci_esta.ci_observability.github import GitHubActionsClient
from ci_esta.ci_observability.models import GitHubJobV1, GitHubRunV1
from ci_esta.workflow_contracts import PR_EVIDENCE_STEP_RUNTIME_PATTERN

#: Workflow events that originate from a pull request.
PR_EVENTS = frozenset({"pull_request", "pull_request_target"})


@dataclass(frozen=True)
class PullRequestResolution:
    number: int | None
    reason: str | None = None


def sticky_error_detail(error: Exception) -> str:
    """Format an actionable sticky publication failure message (with permission hints on 403)."""
    if isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 403:
        return f"{error} (check pull-requests: write permission on the observer workflow)"
    return str(error)


def is_fork_run(run: GitHubRunV1) -> bool:
    """True when the observed workflow run's head repository differs from the base repository."""
    return (
        run.repository is not None
        and run.head_repository is not None
        and run.repository.id is not None
        and run.head_repository.id is not None
        and run.repository.id != run.head_repository.id
    )


def pr_numbers_from_evidence_steps(jobs: list[GitHubJobV1], head_sha: str) -> set[int]:
    """Extract PR numbers from successful ``PR evidence #<N> head <sha>`` steps matching ``head_sha``."""
    expected_sha = head_sha.lower()
    numbers: set[int] = set()
    for job in jobs:
        for step in job.steps:
            if step.conclusion != "success":
                continue
            match = PR_EVIDENCE_STEP_RUNTIME_PATTERN.fullmatch(step.name)
            if match is not None and match.group(2).lower() == expected_sha:
                numbers.add(int(match.group(1)))
    return numbers


def resolve_pull_request_number(
    client: GitHubActionsClient,
    run: GitHubRunV1,
    jobs: list[GitHubJobV1],
) -> PullRequestResolution:
    """
    Resolve the owning pull request when ``pull-request-number`` was omitted or empty.

    Invariants:
    - Non-PR events (``push``, ``schedule``, ``workflow_dispatch``, etc.) never call commit-to-PR
      lookup and return ``(None, None)`` so direct pushes to default branches never post PR comments.
    - ``pull_request_target`` runs execute against the base branch commit (``head_sha`` is base,
      not the PR head), so they only trust ``run.pull_requests`` and never query
      ``/commits/{head_sha}/pulls`` or step markers.
    - ``pull_request`` runs resolve in order: (1) unique ``run.pull_requests`` entry, (2) unique
      successful same-repository ``PR evidence #<N> head <sha>`` step marker, (3) commit-to-PR
      lookup narrowed to exact ``head.sha == run.head_sha`` (then branch, then open state).
    - When a PR run still cannot be resolved, returns a diagnostic reason so sticky updates are
      never silently dropped.
    """
    run_prs = {pr.number for pr in run.pull_requests}
    if run.event not in PR_EVENTS:
        if run.event is None and len(run_prs) == 1:
            return PullRequestResolution(number=next(iter(run_prs)))
        return PullRequestResolution(number=None)

    if len(run_prs) == 1:
        return PullRequestResolution(number=next(iter(run_prs)))

    # On pull_request_target, workflow_run.head_sha points at the base branch (e.g. main),
    # not the PR head commit, so commit-to-PR lookup could match an unrelated merged PR.
    if run.event == "pull_request_target":
        return PullRequestResolution(
            number=None,
            reason=(
                f"pull_request_target run {run.id} omitted pull_requests metadata "
                "(pass pull-request-number explicitly; head_sha is the base branch commit)"
            ),
        )

    if not is_fork_run(run):
        marker_prs = pr_numbers_from_evidence_steps(jobs, run.head_sha)
        if run_prs:
            marker_prs &= run_prs
        if len(marker_prs) == 1:
            return PullRequestResolution(number=next(iter(marker_prs)))

    try:
        pulls = client.pulls_for_commit(run.head_sha)
    except Exception as error:
        if isinstance(error, httpx.HTTPStatusError) and error.response.status_code == 403:
            return PullRequestResolution(
                number=None,
                reason=(
                    f"could not resolve pull request for run {run.id}: commit-to-PR lookup returned "
                    "403 Forbidden (check pull-requests: write/read permission on the observer workflow)"
                ),
            )
        return PullRequestResolution(
            number=None,
            reason=f"could not resolve pull request for run {run.id}: commit-to-PR lookup failed ({error})",
        )

    candidates = pulls
    if any(pr.head is not None and pr.head.sha is not None for pr in candidates):
        expected_sha = run.head_sha.lower()
        candidates = [
            pr
            for pr in candidates
            if pr.head is not None and pr.head.sha is not None and pr.head.sha.lower() == expected_sha
        ]
    if len({pr.number for pr in candidates}) > 1 and run.head_branch:
        branch_matches = [pr for pr in candidates if pr.head is not None and pr.head.ref == run.head_branch]
        if branch_matches:
            candidates = branch_matches
    if len({pr.number for pr in candidates}) > 1:
        open_matches = [pr for pr in candidates if pr.state == "open"]
        if open_matches:
            candidates = open_matches

    numbers = {pr.number for pr in candidates}
    if len(numbers) == 1:
        return PullRequestResolution(number=next(iter(numbers)))
    if len(numbers) > 1:
        return PullRequestResolution(
            number=None,
            reason=f"ambiguous pull requests for run {run.id} at head {run.head_sha[:7]}: {sorted(numbers)}",
        )
    if pulls:
        return PullRequestResolution(
            number=None,
            reason=f"no pull request for run {run.id} currently points to head {run.head_sha[:7]}",
        )
    return PullRequestResolution(
        number=None,
        reason=f"no pull request found for run {run.id} at head {run.head_sha[:7]}",
    )
