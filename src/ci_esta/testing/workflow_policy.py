"""
Repository-wide invariants about GitHub workflow *definitions*.

Each invariant here reads every workflow file in a repository's
``.github/workflows`` and reports the ones that violate it, so a consumer's
test suite pins the property for the whole directory rather than for a
hand-maintained list of file names. That distinction is the point: a list of
names rots silently the moment a workflow is renamed, folded into another one,
or added. gigaverse-backend's first version of the stacked-PR check named
``test.yaml`` and ``typecheck.yaml`` explicitly; when ``typecheck.yaml`` was
folded into ``test.yaml`` and reduced to ``workflow_dispatch``, the check
stopped asserting anything and started raising ``KeyError`` instead.

Base-branch independence
------------------------
``on.pull_request.branches`` is a filter on the pull request's **base**
branch, not its head. A workflow that declares ``branches: [main]`` therefore
runs for a PR into ``main`` and is skipped entirely for a stacked PR whose base
is another feature branch — the PR reports no checks at all, which reads as
"nothing to run" rather than "not evaluated". Stacked PRs are how large changes
get reviewed here, so validation must not depend on what a PR is based on.

``branches-ignore`` fails the same way from the other side, and
``pull_request_target`` carries the identical filter semantics, so all four
combinations are in scope.

The matching ``push`` trigger is *not* in scope: there the filter selects which
protected branch was pushed, which is exactly what it should do.

Yielding to cancellation
------------------------
GitHub re-evaluates a job's ``if`` when the run is cancelled and lets the job
start or keep running while that condition is still true. ``always()`` is
unconditionally true, so a job guarded by it ignores ``cancel-in-progress``: it
runs to completion, holds the workflow's concurrency group, and the superseding
run waits behind it with none of its required checks reported. ``!cancelled()``
keeps the "run even after a failed or skipped prerequisite" behaviour that
nearly every ``always()`` job actually wants, without the immunity.

Measured on gigaverse-backend#4926: a superseded shard job *started* one second
after four sibling jobs of the same run had already been cancelled, then ran to
``success`` for another 4m39s, and two supersessions added 8m29s of pure queue
delay. The same job on the same runner pool, switched to ``!cancelled()`` and
superseded again, ended as ``cancelled`` after 1m09s.

Scope is asked per job, because a job can be cancellable when its workflow is
not: a workflow whose runs can be cancelled, a reusable workflow that inherits
a cancelling caller, and any job carrying its own cancelling ``concurrency:``
block. A workflow that can never cancel a run cannot strand anything, which is
why a deploy pipeline's ``always()`` summary job stays legal.

Implicit ``success()`` after skipped ancestors
----------------------------------------------
When a job's ``if`` omits status check functions (``always()``, ``success()``,
``failure()``, ``cancelled()``), or when ``if`` is omitted altogether, GitHub
Actions implicitly prepends ``success() &&``. Crucially, ``success()`` checks
**every transitive ancestor** in the ``needs`` graph, not just direct ``needs``.

Introducing a conditional early job (such as a release-only classifier or a
stale-rerun guard) in front of a skip-tolerant planner (``!cancelled()``) lets
the planner run and succeed when the early job is skipped on ordinary pull
requests. Any downstream job that depends on that planner without a status
check function still sees the skipped ancestor through implicit ``success()``
and is silently skipped on ordinary pull requests even when its direct
prerequisite succeeded.

``actions/release-scope`` caller wiring
---------------------------------------
``actions/release-scope`` verifies live pull-request and branch state through
the GitHub API and validates the two-parent merge commit locally via Git,
failing closed to ``release-only: 'false'`` on any error. Missing
``pull-requests: read`` / ``contents: read`` permissions, a shallow
``fetch-depth: 1`` checkout (including the omitted default), a missing
checkout, or a direct PR-head ``ref`` checkout silently turns the classifier
into a permanent no-op.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Collection, Iterable
from enum import StrEnum
from pathlib import Path
from typing import Protocol, TypeVar

import yaml
from pydantic import BaseModel, ConfigDict

from ci_esta.workflow_graph import job_needs


class _KeyedFinding(Protocol):
    @property
    def key(self) -> str: ...


_FindingT = TypeVar("_FindingT", bound=_KeyedFinding)


def _filter_allowed(
    findings: list[_FindingT],
    allow: Collection[str],
    stale_label: str,
) -> list[_FindingT]:
    """Return unallowed findings, failing loudly when an ``allow`` entry no longer matches anything."""
    offenders = [item for item in findings if item.key not in allow]
    if not offenders:
        stale = sorted(set(allow) - {item.key for item in findings})
        if stale:
            raise AssertionError(
                f"These allow entries no longer match {stale_label} and should be removed: " + ", ".join(stale)
            )
    return offenders

WORKFLOW_SUFFIXES = (".yml", ".yaml")

# Both events apply `branches` to the pull request's base branch.
PULL_REQUEST_EVENTS = ("pull_request", "pull_request_target")

# `branches` keeps only the listed bases; `branches-ignore` drops them. Either
# way the trigger depends on what the PR is based on.
BASE_BRANCH_FILTER_KEYS = ("branches", "branches-ignore")

# A parsed workflow's keys are not all `str`: YAML 1.1 reads the unquoted `on`
# trigger key as the boolean True, so the mapping is genuinely object-keyed.
WorkflowDocument = dict[object, object]


class BaseBranchFilteredTrigger(BaseModel):
    """One pull-request trigger that a stacked PR's base branch can switch off."""

    model_config = ConfigDict(frozen=True)

    workflow: str
    event: str
    filter_key: str
    patterns: tuple[str, ...]

    @property
    def key(self) -> str:
        """The ``<workflow file>:<event>`` spelling used to allow a trigger explicitly."""
        return f"{self.workflow}:{self.event}"


def _triggers(document: WorkflowDocument) -> object:
    # `on` is a YAML 1.1 boolean, so safe_load yields the key True. Both
    # spellings appear in the wild depending on quoting.
    if "on" in document:
        return document["on"]
    return document.get(True)


def iter_workflow_files(workflow_dir: Path) -> list[Path]:
    """Every workflow definition directly inside ``workflow_dir``, in a stable order."""
    return sorted(
        path
        for path in workflow_dir.glob("*")
        # `is_file()` because a *directory* named `foo.yaml` matches the suffix
        # test and then raises on read.
        if path.suffix in WORKFLOW_SUFFIXES and path.is_file()
    )


def require_workflow_files(workflow_dir: Path) -> list[Path]:
    """
    Every workflow in ``workflow_dir``, refusing to report success on nothing.

    A directory-wide invariant is vacuously true over an empty directory, so a
    mistyped path (``.github/workflow``) or a call from the wrong repository
    root makes the assertion pass forever while checking nothing -- the exact
    silent-green failure these invariants exist to catch. Every assertion in
    this module goes through here so that mistake fails loudly and immediately.
    """
    workflows = iter_workflow_files(workflow_dir)
    if not workflows:
        raise AssertionError(
            f"No workflow files found under {workflow_dir}. A directory invariant over an empty "
            "directory passes without checking anything, so this is reported as a failure: fix the "
            "path the test passes in rather than the workflows."
        )
    return workflows


def _base_branch_filters(triggers: object) -> Iterable[tuple[str, str, tuple[str, ...]]]:
    """Every ``(event, filter key, patterns)`` a mapping-form trigger block declares."""
    # `on: pull_request` and `on: [push, pull_request]` cannot carry a filter at
    # all, so only the mapping form can violate the invariant.
    if not isinstance(triggers, dict):
        return
    for event in PULL_REQUEST_EVENTS:
        configuration = triggers.get(event)
        if not isinstance(configuration, dict):
            continue
        for filter_key in BASE_BRANCH_FILTER_KEYS:
            patterns = configuration.get(filter_key)
            if patterns is None:
                continue
            listed = patterns if isinstance(patterns, list) else [patterns]
            yield event, filter_key, tuple(str(pattern) for pattern in listed)


def find_base_branch_filtered_triggers(workflow_dir: Path) -> list[BaseBranchFilteredTrigger]:
    """Every pull-request trigger in ``workflow_dir`` that filters on the base branch."""
    filtered: list[BaseBranchFilteredTrigger] = []
    for path in require_workflow_files(workflow_dir):
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            continue
        for event, filter_key, patterns in _base_branch_filters(_triggers(document)):
            filtered.append(
                BaseBranchFilteredTrigger(
                    workflow=path.name,
                    event=event,
                    filter_key=filter_key,
                    patterns=patterns,
                )
            )
    return filtered


def assert_pr_triggers_ignore_base_branch(
    workflow_dir: Path,
    *,
    allow: Collection[str] = (),
) -> None:
    """
    Fail when a pull-request trigger only fires for certain base branches.

    ``allow`` holds ``"<workflow file>:<event>"`` entries for triggers that
    genuinely belong to one base branch — a workflow that acts on a merge into
    a protected branch, say. Each entry silently exempts every stacked PR from
    that workflow, so it needs a stated reason at the call site.
    """
    offenders = [trigger for trigger in find_base_branch_filtered_triggers(workflow_dir) if trigger.key not in allow]
    if not offenders:
        return
    detail = "\n".join(f"  {trigger.key}\n    {trigger.filter_key}: {list(trigger.patterns)}" for trigger in offenders)
    raise AssertionError(
        "These pull-request triggers filter on the PR's base branch, so a stacked PR based on "
        "another feature branch never runs them and reports no check at all:\n"
        f"{detail}\n"
        "Delete the branch filter from the pull_request trigger; the push trigger's own filter "
        "already scopes protected-branch runs."
    )


# Match the calls, not one conventional spelling. GitHub's expression functions
# are case-insensitive, whitespace inside a call is legal, and the negation is
# written both `!cancelled()` and `!(cancelled())`. Missing any of those would
# either wave a real offender through or reject correct code.
_ALWAYS = re.compile(r"\balways\s*\(\s*\)", re.IGNORECASE)
_NOT_CANCELLED = re.compile(r"!\s*\(?\s*cancelled\s*\(\s*\)", re.IGNORECASE)


class CancelImmuneJob(BaseModel):
    """One job whose condition survives the cancellation of its own run."""

    model_config = ConfigDict(frozen=True)

    workflow: str
    job_id: str
    condition: str

    @property
    def key(self) -> str:
        """The ``<workflow file>:<job id>`` spelling used to allow a job explicitly."""
        return f"{self.workflow}:{self.job_id}"


def job_is_cancel_immune(condition: str | None) -> bool:
    """True when ``condition`` forces the job to run even after its run is cancelled."""
    if not condition:
        return False
    text = " ".join(str(condition).split())
    return bool(_ALWAYS.search(text)) and not _NOT_CANCELLED.search(text)


def _concurrency_cancels(concurrency: object) -> bool:
    """True when a ``concurrency:`` block can cancel whatever it governs."""
    if isinstance(concurrency, dict):
        cancel = concurrency.get("cancel-in-progress", False)
    else:
        # `concurrency: <group>` is the group-only shorthand; it queues, never cancels.
        cancel = False
    if isinstance(cancel, str):
        # An expression is only known at run time, so treat anything that is not
        # a literal false as able to cancel.
        return cancel.strip().lower() not in {"", "false"}
    return bool(cancel)


def workflow_can_cancel(document: WorkflowDocument) -> bool:
    """True when a run of this workflow can be cancelled by a newer one."""
    return _concurrency_cancels(document.get("concurrency"))


def job_can_cancel(job: dict[object, object]) -> bool:
    """
    True when this job's own concurrency group can cancel it.

    A job may carry a ``concurrency:`` block even when its workflow carries
    none, so this has to be asked per job rather than inferred from the
    workflow. Three workflows across these repositories have that shape today.
    """
    return _concurrency_cancels(job.get("concurrency"))


def workflow_is_reusable(document: WorkflowDocument) -> bool:
    """True when the workflow is called by another and inherits its concurrency group."""
    triggers = _triggers(document)
    if isinstance(triggers, str):
        return triggers == "workflow_call"
    if isinstance(triggers, dict | list):
        return "workflow_call" in triggers
    return False


def local_reusable_callees(document: WorkflowDocument) -> set[str]:
    """File names of workflows in the same directory that this one calls."""
    jobs = document.get("jobs")
    if not isinstance(jobs, dict):
        return set()
    callees: set[str] = set()
    for job in jobs.values():
        uses = job.get("uses") if isinstance(job, dict) else None
        if isinstance(uses, str) and uses.startswith("./.github/workflows/"):
            callees.add(uses.split("/")[-1].split("@")[0])
    return callees


def workflows_in_scope(documents: dict[str, WorkflowDocument]) -> set[str]:
    """
    The workflows whose jobs a cancellation could strand.

    A workflow that cancels its own runs is in scope directly. A reusable
    workflow has no concurrency of its own, so it inherits the question from
    whoever calls it: in scope when a caller in this directory is, and out of
    scope when every local caller never cancels. That last case is real and
    worth the graph walk, because a deploy pipeline deliberately has no
    cancellation and its called stages legitimately use ``always()``. A
    reusable workflow with no local caller is assumed to be called from another
    repository, which is what reusable workflows published for consumers are
    for, so it stays in scope.
    """
    in_scope = {name for name, document in documents.items() if workflow_can_cancel(document)}
    callers: dict[str, set[str]] = {}
    for name, document in documents.items():
        for callee in local_reusable_callees(document):
            callers.setdefault(callee, set()).add(name)
    in_scope |= {name for name, document in documents.items() if workflow_is_reusable(document) and name not in callers}
    # A callee inherits scope from any caller, and a caller may itself be a
    # callee, so propagate until the set stops growing.
    while True:
        inherited = {callee for callee, names in callers.items() if names & in_scope}
        if inherited <= in_scope:
            return in_scope
        in_scope |= inherited


def load_workflows(workflow_dir: Path) -> dict[str, WorkflowDocument]:
    """Every parsed workflow mapping in ``workflow_dir``, keyed by file name."""
    documents: dict[str, WorkflowDocument] = {}
    for path in require_workflow_files(workflow_dir):
        try:
            document = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as error:
            raise ValueError(f"{path.name}: cannot parse workflow: {error}") from error
        if isinstance(document, dict):
            documents[path.name] = document
    return documents


def find_cancel_immune_jobs(workflow_dir: Path) -> list[CancelImmuneJob]:
    """Every job in ``workflow_dir`` whose condition would survive its run being cancelled."""
    documents = load_workflows(workflow_dir)
    in_scope = workflows_in_scope(documents)
    immune: list[CancelImmuneJob] = []
    for name in sorted(documents):
        jobs = documents[name].get("jobs")
        if not isinstance(jobs, dict):
            continue
        for job_id, job in jobs.items():
            if not isinstance(job, dict):
                continue
            if name not in in_scope and not job_can_cancel(job):
                continue
            condition = job.get("if")
            if job_is_cancel_immune(condition if isinstance(condition, str) else None):
                immune.append(
                    CancelImmuneJob(
                        workflow=name,
                        job_id=str(job_id),
                        condition=" ".join(str(condition).split()),
                    )
                )
    return immune


def assert_no_cancel_immune_jobs(workflow_dir: Path, *, allow: Collection[str] = ()) -> None:
    """
    Fail when a job that a cancellation should reach ignores it.

    ``allow`` holds ``"<workflow file>:<job id>"`` entries for jobs that must
    genuinely outlive a cancelled run. Each one keeps a superseding run queued
    for that job's full duration, so it needs a stated reason at the call site.
    """
    immune = find_cancel_immune_jobs(workflow_dir)
    offenders = _filter_allowed(immune, allow, "a cancel-immune job")
    if not offenders:
        return
    detail = "\n".join(f"  {job.key}\n    if: {job.condition}" for job in offenders)
    raise AssertionError(
        "These jobs ignore cancel-in-progress, so a superseded run keeps them running and "
        "holds its concurrency group while the replacement run waits:\n"
        f"{detail}\n"
        "Replace always() with !cancelled() to keep the run-after-failed-or-skipped-prerequisite "
        "behaviour without the immunity."
    )


# GitHub omits implicit `success() &&` only when one of the four status check
# functions appears in the job's `if:` expression.
_STATUS_FUNCTION = re.compile(r"\b(?:always|success|failure|cancelled)\s*\(\s*\)", re.IGNORECASE)

# Status expressions that evaluate to true when an ancestor was skipped on a
# non-cancelled run.
_ALLOWS_SKIPPED_ANCESTOR = re.compile(
    r"\balways\s*\(\s*\)|!\s*\(?\s*(?:cancelled|failure|success)\s*\(\s*\)",
    re.IGNORECASE,
)

# Conditions that only inspect run status (or literal `true`) and never skip a
# job on their own when its ancestors succeeded.
_NON_SKIPPING_CONDITION = re.compile(
    r"^\s*(?:true|always\s*\(\s*\)|success\s*\(\s*\)|!\s*\(?\s*cancelled\s*\(\s*\)\s*\)?"
    r"|always\s*\(\s*\)\s*&&\s*!\s*\(?\s*cancelled\s*\(\s*\)\s*\)?"
    r"|!\s*\(?\s*cancelled\s*\(\s*\)\s*\)?\s*&&\s*always\s*\(\s*\))\s*$",
    re.IGNORECASE,
)


class ImplicitSuccessJob(BaseModel):
    """A job whose implicit ``success()`` can be suppressed by a skipped ancestor."""

    model_config = ConfigDict(frozen=True)

    workflow: str
    job_id: str
    condition: str | None
    direct_needs: tuple[str, ...]
    skipped_ancestors: tuple[str, ...]

    @property
    def key(self) -> str:
        """The ``<workflow file>:<job id>`` spelling used to allow a job explicitly."""
        return f"{self.workflow}:{self.job_id}"


def _unwrap_expression(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("${{") and stripped.endswith("}}"):
        return stripped[3:-2].strip()
    return stripped


def _iter_unquoted(text: str) -> Iterable[tuple[int, str, int]]:
    """Yield ``(index, char, paren_depth)`` for characters outside single-quoted GHA strings."""
    depth = 0
    in_quote = False
    i = 0
    while i < len(text):
        ch = text[i]
        if in_quote:
            if ch == "'":
                if i + 1 < len(text) and text[i + 1] == "'":
                    i += 2
                    continue
                in_quote = False
            i += 1
            continue
        if ch == "'":
            in_quote = True
            i += 1
            continue
        if ch == "(":
            depth += 1
            yield i, ch, depth
        elif ch == ")":
            yield i, ch, depth
            if depth > 0:
                depth -= 1
        else:
            yield i, ch, depth
        i += 1


def _strip_quoted_literals(text: str) -> str:
    """Replace single-quoted string literals with ``''`` so regexes never match inside string data."""
    out: list[str] = []
    in_quote = False
    i = 0
    while i < len(text):
        ch = text[i]
        if in_quote:
            if ch == "'":
                if i + 1 < len(text) and text[i + 1] == "'":
                    i += 2
                    continue
                in_quote = False
                out.append("'")
            i += 1
            continue
        if ch == "'":
            in_quote = True
            out.append("'")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


def _strip_outer_parens(expr: str) -> str:
    text = expr.strip()
    while text.startswith("(") and text.endswith(")"):
        closes_at_end = False
        for index, ch, depth in _iter_unquoted(text):
            if ch == ")" and depth == 1:
                closes_at_end = index == len(text) - 1
                break
        if not closes_at_end:
            break
        text = text[1:-1].strip()
    return text


def _top_level_and_clauses(expr: str) -> list[str]:
    """Return flattened top-level ``&&`` clauses, refusing to split across ``||``."""
    text = _strip_outer_parens(_unwrap_expression(expr))
    and_positions: list[int] = []
    skip_until = -1
    for index, _ch, depth in _iter_unquoted(text):
        if index < skip_until or depth != 0:
            continue
        two = text[index : index + 2]
        if two == "||":
            # `||` has lower precedence than `&&`, so no single conjunct is required.
            return [text]
        if two == "&&":
            and_positions.append(index)
            skip_until = index + 2
    if not and_positions:
        return [text]
    clauses: list[str] = []
    start = 0
    for pos in and_positions:
        clauses.extend(_top_level_and_clauses(text[start:pos]))
        start = pos + 2
    clauses.extend(_top_level_and_clauses(text[start:]))
    return clauses


def _requires_need_success(condition: str, need_id: str) -> bool:
    """True when ``condition`` unconditionally requires ``needs.<need_id>.result == 'success'``."""
    escaped = re.escape(need_id)
    pattern = re.compile(
        rf"^(?:needs\.{escaped}\.result\s*==\s*'success'|'success'\s*==\s*needs\.{escaped}\.result)$",
        re.IGNORECASE,
    )
    return any(pattern.fullmatch(_strip_outer_parens(clause)) for clause in _top_level_and_clauses(condition))


def _job_can_skip(job: dict[object, object]) -> bool:
    condition = job.get("if")
    if condition is None:
        return False
    if isinstance(condition, bool):
        return not condition
    text = _strip_outer_parens(_unwrap_expression(str(condition)))
    return bool(text) and not _NON_SKIPPING_CONDITION.fullmatch(text)


def _job_allows_skipped_ancestor(job: dict[object, object]) -> bool:
    condition = job.get("if")
    return isinstance(condition, str) and bool(_ALLOWS_SKIPPED_ANCESTOR.search(_strip_quoted_literals(condition)))


def _job_has_implicit_success(job: dict[object, object]) -> bool:
    condition = job.get("if")
    if condition is None:
        return True
    if isinstance(condition, bool):
        # `if: true` still gets implicit `success() &&`; `if: false` is disabled.
        return condition
    if not isinstance(condition, str):
        return False
    return not _STATUS_FUNCTION.search(_strip_quoted_literals(condition))


def find_implicit_success_in_workflow(workflow: str, document: WorkflowDocument) -> list[ImplicitSuccessJob]:
    """
    Every job in one workflow whose implicit ``success()`` can be suppressed by a skipped ancestor.

    ENFORCEMENT: Propagate skippable ancestors through jobs that explicitly opt
    out of implicit ``success()`` (via ``!cancelled()``, ``always()``,
    ``!failure()``, or ``!success()``) without requiring that ancestor to
    succeed, then flag downstream jobs that rely on implicit ``success()``.
    """
    raw_jobs = document.get("jobs")
    if not isinstance(raw_jobs, dict):
        return []
    jobs = {str(job_id): job for job_id, job in raw_jobs.items() if isinstance(job, dict)}
    needs_by_job = {job_id: [need for need in job_needs(job) if need in jobs] for job_id, job in jobs.items()}

    # Fixed-point over skip-tolerant jobs: which skippable ancestors can be
    # skipped while this job still runs and succeeds.
    bridge_skipped: dict[str, set[str]] = {job_id: set() for job_id in jobs}
    changed = True
    while changed:
        changed = False
        for job_id, job in jobs.items():
            if not _job_allows_skipped_ancestor(job):
                continue
            condition = str(job.get("if", ""))
            direct_needs = needs_by_job[job_id]
            required_success = {need for need in direct_needs if _requires_need_success(condition, need)}
            before = len(bridge_skipped[job_id])
            for need in direct_needs:
                # Filter out any ancestor that this job directly requires to succeed (diamond graphs).
                bridge_skipped[job_id].update(bridge_skipped[need] - required_success)
                if _job_can_skip(jobs[need]) and need not in required_success:
                    bridge_skipped[job_id].add(need)
            if len(bridge_skipped[job_id]) > before:
                changed = True

    # Fixed-point over implicit-`success()` jobs reachable from those bridges
    # (including chains of implicit-`success()` jobs so the whole subtree is fixed at once).
    flagged_skipped: dict[str, set[str]] = {job_id: set() for job_id in jobs}
    changed = True
    while changed:
        changed = False
        for job_id, job in jobs.items():
            if not _job_has_implicit_success(job):
                continue
            before = len(flagged_skipped[job_id])
            for need in needs_by_job[job_id]:
                flagged_skipped[job_id].update(bridge_skipped[need])
                flagged_skipped[job_id].update(flagged_skipped[need])
            if len(flagged_skipped[job_id]) > before:
                changed = True

    findings: list[ImplicitSuccessJob] = []
    for job_id, job in jobs.items():
        if not flagged_skipped[job_id]:
            continue
        condition = job.get("if")
        findings.append(
            ImplicitSuccessJob(
                workflow=workflow,
                job_id=job_id,
                condition=" ".join(str(condition).split()) if isinstance(condition, str) else None,
                direct_needs=tuple(needs_by_job[job_id]),
                skipped_ancestors=tuple(sorted(flagged_skipped[job_id])),
            )
        )
    return findings


def find_implicit_success_on_skipped_ancestors(workflow_dir: Path) -> list[ImplicitSuccessJob]:
    """Every job in ``workflow_dir`` whose implicit ``success()`` can be suppressed by a skipped ancestor."""
    documents = load_workflows(workflow_dir)
    findings: list[ImplicitSuccessJob] = []
    for name in sorted(documents):
        findings.extend(find_implicit_success_in_workflow(name, documents[name]))
    return findings


def assert_no_implicit_success_on_skipped_ancestors(
    workflow_dir: Path,
    *,
    allow: Collection[str] = (),
) -> None:
    """
    Fail when a job relies on implicit ``success()`` behind a skip-tolerant ancestor.

    ``allow`` holds ``"<workflow file>:<job id>"`` entries for jobs that
    intentionally skip whenever a transitive ancestor was skipped.
    """
    found = find_implicit_success_on_skipped_ancestors(workflow_dir)
    offenders = _filter_allowed(found, allow, "an implicit-success job")
    if not offenders:
        return
    lines: list[str] = []
    for job in offenders:
        cond = job.condition if job.condition is not None else "<omitted>"
        lines.append(
            f"  {job.key}\n"
            f"    needs: {list(job.direct_needs)} (skipped ancestors: {', '.join(job.skipped_ancestors)})\n"
            f"    if: {cond}"
        )
    detail = "\n".join(lines)
    raise AssertionError(
        "These jobs omit a GitHub status check function, so GitHub Actions prepends implicit "
        "success() across all transitive ancestors and skips them whenever an upstream conditional "
        "job is skipped (even after their direct prerequisite succeeded):\n"
        f"{detail}\n"
        "Guard each job with !cancelled() and explicit direct-need checks "
        "(for example, !cancelled() && needs.<prerequisite>.result == 'success')."
    )


_RELEASE_SCOPE_REMOTE = "gigaverse-app/ci-esta/actions/release-scope"
_RELEASE_SCOPE_REQUIRED_SCOPES = ("contents", "pull-requests")
_GRANTED_PERMISSION_LEVELS = frozenset({"read", "write"})
_READ_OR_WRITE_ALL = frozenset({"read-all", "write-all"})
_DIRECT_HEAD_REFS = frozenset(
    {
        "github.event.pull_request.head.sha",
        "github.event.pull_request.head.ref",
        "github.head_ref",
    }
)
_GIT_FETCH = re.compile(r"\bgit\b[^\n;&|]*\bfetch\b")


class ReleaseScopeIssueCode(StrEnum):
    """Concrete caller wiring defect that makes ``actions/release-scope`` fail closed."""

    MISSING_PERMISSIONS = "missing-permissions"
    MISSING_CHECKOUT = "missing-checkout"
    SHALLOW_CHECKOUT = "shallow-checkout"
    DIRECT_HEAD_CHECKOUT = "direct-head-checkout"


class ReleaseScopeWiringIssue(BaseModel):
    """One caller misconfiguration on a job invoking ``actions/release-scope``."""

    model_config = ConfigDict(frozen=True)

    workflow: str
    job_id: str
    code: ReleaseScopeIssueCode
    detail: str

    @property
    def key(self) -> str:
        """The ``<workflow file>:<job id>:<code>`` spelling used to allow an issue explicitly."""
        return f"{self.workflow}:{self.job_id}:{self.code}"


def _is_release_scope_step(step: dict[object, object]) -> bool:
    uses = step.get("uses")
    if not isinstance(uses, str):
        return False
    target = uses.split("@", 1)[0].rstrip("/").lower()
    return (
        target == _RELEASE_SCOPE_REMOTE
        or target == "./actions/release-scope"
        or (target.startswith("./") and target.endswith("/actions/release-scope"))
    )


def _only_workflow_call_trigger(document: WorkflowDocument) -> bool:
    triggers = _triggers(document)
    if isinstance(triggers, str):
        return triggers == "workflow_call"
    if isinstance(triggers, list):
        return set(triggers) == {"workflow_call"}
    if isinstance(triggers, dict):
        return set(triggers) == {"workflow_call"}
    return False


def _missing_release_scope_permissions(document: WorkflowDocument, job: dict[object, object]) -> list[str] | None:
    """
    Return missing required permission scopes, or ``None`` when inherited from a reusable caller.

    ENFORCEMENT: Job-level ``permissions:`` replaces workflow-level
    ``permissions:`` completely (including ``{}``). ``actions/release-scope``
    calls ``pulls.get`` and ``repos.getBranch``, requiring both
    ``contents: read`` and ``pull-requests: read``.
    """
    if "permissions" in job:
        effective = job["permissions"]
    elif "permissions" in document:
        effective = document["permissions"]
    else:
        return None if _only_workflow_call_trigger(document) else list(_RELEASE_SCOPE_REQUIRED_SCOPES)

    if isinstance(effective, str) and effective.strip().lower() in _READ_OR_WRITE_ALL:
        return []
    if isinstance(effective, dict):
        missing = [
            scope
            for scope in _RELEASE_SCOPE_REQUIRED_SCOPES
            if str(effective.get(scope, "")).strip().lower() not in _GRANTED_PERMISSION_LEVELS
        ]
        return missing
    return list(_RELEASE_SCOPE_REQUIRED_SCOPES)


def _is_root_checkout_step(step: dict[object, object]) -> bool:
    uses = step.get("uses")
    if not isinstance(uses, str) or not uses.lower().startswith("actions/checkout@"):
        return False
    inputs = step.get("with")
    if not isinstance(inputs, dict):
        return True
    repo = inputs.get("repository")
    if repo is not None:
        repo_text = _unwrap_expression(str(repo)).lower()
        if repo_text and repo_text != "github.repository":
            return False
    checkout_path = inputs.get("path")
    if checkout_path is not None:
        stripped = str(checkout_path).strip()
        if stripped and posixpath.normpath(stripped) != ".":
            return False
    return True


def _literal_fetch_depth(value: object) -> int | None:
    """Return literal integer ``fetch-depth``, ``1`` when omitted, or ``None`` for dynamic expressions."""
    if value is None:
        return 1
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value).strip()
    if not text:
        return 1
    if "${{" in text:
        unwrapped = _unwrap_expression(text).strip("'\"")
        if re.fullmatch(r"-?\d+", unwrapped):
            return int(unwrapped)
        return None
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    return None


def _is_direct_head_ref(value: object) -> bool:
    if not isinstance(value, str):
        return False
    return _unwrap_expression(value).lower() in _DIRECT_HEAD_REFS


def _check_release_scope_checkout(
    prior: list[dict[object, object]],
) -> list[tuple[ReleaseScopeIssueCode, str]]:
    """Inspect checkout presence, depth, and ref immediately preceding one ``release-scope`` step."""
    checkout_index = next(
        (idx for idx in range(len(prior) - 1, -1, -1) if _is_root_checkout_step(prior[idx])),
        None,
    )
    if checkout_index is None:
        has_custom_setup = any(
            isinstance(step.get("run"), str)
            or (isinstance(step.get("uses"), str) and step["uses"].startswith("./"))
            for step in prior
        )
        if not has_custom_setup:
            return [
                (
                    ReleaseScopeIssueCode.MISSING_CHECKOUT,
                    "no actions/checkout step precedes actions/release-scope",
                )
            ]
        return []

    found: list[tuple[ReleaseScopeIssueCode, str]] = []
    checkout_inputs = prior[checkout_index].get("with")
    inputs_map = checkout_inputs if isinstance(checkout_inputs, dict) else {}
    depth = _literal_fetch_depth(inputs_map.get("fetch-depth"))
    if depth is not None and depth != 0 and depth < 2:
        intervening_fetch = any(
            isinstance(step.get("run"), str) and _GIT_FETCH.search(step["run"])
            for step in prior[checkout_index + 1 :]
        )
        if not intervening_fetch:
            raw_depth = inputs_map.get("fetch-depth")
            desc = "omitted fetch-depth (defaults to 1)" if raw_depth is None else f"fetch-depth: {raw_depth!r}"
            found.append(
                (
                    ReleaseScopeIssueCode.SHALLOW_CHECKOUT,
                    f"actions/checkout uses {desc}; set fetch-depth: 2 (or 0) so both merge parents are present",
                )
            )
    if _is_direct_head_ref(inputs_map.get("ref")):
        found.append(
            (
                ReleaseScopeIssueCode.DIRECT_HEAD_CHECKOUT,
                f"actions/checkout checks out direct PR head ref {inputs_map['ref']!r} instead of the PR merge commit",
            )
        )
    return found


def find_release_scope_issues_in_workflow(workflow: str, document: WorkflowDocument) -> list[ReleaseScopeWiringIssue]:
    """
    Every ``actions/release-scope`` caller wiring defect in one workflow.

    ENFORCEMENT: Every job invoking ``actions/release-scope`` must grant
    ``contents: read`` and ``pull-requests: read`` and check out the PR merge
    tree with ``fetch-depth: 0`` or ``fetch-depth >= 2`` (not the default
    shallow depth ``1`` or a direct PR-head ref).
    """
    raw_jobs = document.get("jobs")
    if not isinstance(raw_jobs, dict):
        return []
    issues: list[ReleaseScopeWiringIssue] = []
    for raw_job_id, job in raw_jobs.items():
        if not isinstance(job, dict):
            continue
        steps = job.get("steps")
        if not isinstance(steps, list):
            continue
        scope_indices = [
            index
            for index, step in enumerate(steps)
            if isinstance(step, dict) and _is_release_scope_step(step)
        ]
        if not scope_indices:
            continue
        job_id = str(raw_job_id)
        seen_codes: set[ReleaseScopeIssueCode] = set()

        def _record(code: ReleaseScopeIssueCode, detail: str) -> None:
            if code not in seen_codes:
                seen_codes.add(code)
                issues.append(ReleaseScopeWiringIssue(workflow=workflow, job_id=job_id, code=code, detail=detail))

        missing_scopes = _missing_release_scope_permissions(document, job)
        if missing_scopes:
            needed = ", ".join(f"{scope}: read" for scope in missing_scopes)
            _record(
                ReleaseScopeIssueCode.MISSING_PERMISSIONS,
                f"effective permissions omit {needed} (required for pulls.get and repos.getBranch)",
            )

        for scope_index in scope_indices:
            prior = [step for step in steps[:scope_index] if isinstance(step, dict)]
            for code, detail in _check_release_scope_checkout(prior):
                _record(code, detail)
    return issues


def find_release_scope_wiring_issues(workflow_dir: Path) -> list[ReleaseScopeWiringIssue]:
    """Every ``actions/release-scope`` wiring defect across workflows in ``workflow_dir``."""
    documents = load_workflows(workflow_dir)
    issues: list[ReleaseScopeWiringIssue] = []
    for name in sorted(documents):
        issues.extend(find_release_scope_issues_in_workflow(name, documents[name]))
    return issues


def assert_release_scope_wiring(workflow_dir: Path, *, allow: Collection[str] = ()) -> None:
    """
    Fail when a job invoking ``actions/release-scope`` lacks required permissions or checkout history.

    ``allow`` holds ``"<workflow file>:<job id>:<code>"`` entries for intentional
    exceptions (for example, a custom composite checkout wrapper).
    """
    issues = find_release_scope_wiring_issues(workflow_dir)
    offenders = _filter_allowed(issues, allow, "a release-scope wiring issue")
    if not offenders:
        return
    detail = "\n".join(f"  {issue.key}\n    {issue.detail}" for issue in offenders)
    raise AssertionError(
        "These jobs invoke actions/release-scope with wiring that forces it to fail closed to "
        "release-only='false' at run time:\n"
        f"{detail}\n"
        "Grant contents: read and pull-requests: read, and check out the default PR merge commit "
        "with fetch-depth: 2 (or 0)."
    )
