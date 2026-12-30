"""Ranks the fixes so that each minute is counted once."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from decimal import Decimal

from ci_esta.ci_observability.waste.amounts import difference, price, total
from ci_esta.ci_observability.waste.causes import ADVICE, Claim
from ci_esta.ci_observability.waste.history import Work
from ci_esta.ci_observability.waste.models import AmountV1, Cause, ExampleV1, FixV1

#: What a fix adds to the ones taken before it, for each claim to which it still adds time.
Gains = list[tuple[Claim, AmountV1]]


def rank_fixes(claims: Iterable[Claim], private: bool | None) -> list[FixV1]:
    """Take the fix that adds most, then the one that adds most to it, until none adds time."""
    waiting: dict[tuple[str, Cause], list[Claim]] = defaultdict(list)
    for claim in claims:
        waiting[claim.work.run.path or "", claim.cause].append(claim)
    left: dict[Work, float] = {}
    gains = {fix: _gains(found, left, private) for fix, found in waiting.items()}
    ranked: list[FixV1] = []
    while gains:
        best = min(gains, key=lambda fix: _order(fix, gains[fix]))
        workflow, cause = best
        if not (taken := gains.pop(best)):
            break
        ranked.append(_fix(len(ranked) + 1, cause, workflow, taken))
        left.update((claim.work, claim.seconds_left) for claim, _ in taken)
        # Only fixes of the same workflow can share a job.
        gains.update({fix: _gains(waiting[fix], left, private) for fix in gains if fix[0] == workflow})
    return ranked


def _gains(claims: Iterable[Claim], left: dict[Work, float], private: bool | None) -> Gains:
    return [(claim, difference(price(claim.work, private, seconds), price(claim.work, private, claim.seconds_left)))
            for claim in claims if (seconds := left.get(claim.work, claim.work.seconds)) > claim.seconds_left]


def _order(fix: tuple[str, Cause], gains: Gains) -> tuple[object, ...]:
    """Dollars decide when they are known, then billed minutes, which matter on free runners too, then time."""
    workflow, cause = fix
    added = total(amount for _, amount in gains)
    return (-(added.estimated_cost_usd or Decimal(0)), -added.billed_minutes, -added.runner_seconds,
            list(Cause).index(cause), workflow)


def _fix(rank: int, cause: Cause, workflow: str, gains: Gains) -> FixV1:
    seconds: dict[int, float] = defaultdict(float)
    related: dict[int, int | None] = {}
    for claim, amount in gains:
        run_id = claim.work.run.id
        seconds[run_id] += amount.runner_seconds
        related.setdefault(run_id, claim.related_run_id)
    longest = sorted(seconds, key=lambda run_id: (-seconds[run_id], run_id))[:3]
    return FixV1(rank=rank, cause=cause, workflow=workflow, runs=len(seconds), jobs=len(gains),
                 saves=total(amount for _, amount in gains),
                 examples=[ExampleV1(run_id=run_id, related_run_id=related[run_id]) for run_id in longest],
                 advice=ADVICE[cause])
