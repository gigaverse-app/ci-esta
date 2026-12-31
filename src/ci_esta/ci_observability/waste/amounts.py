"""Prices of jobs, their sums, 30-day amounts and the estimated bill. Sums stay exact until they are scaled."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from ci_esta.ci_observability.pricing import STANDARD_LABEL_SKUS, estimate_job_cost, rounded_minutes
from ci_esta.ci_observability.waste.history import Work, was_read
from ci_esta.ci_observability.waste.models import AmountV1, BillV1, PeriodV1, Plan

#: `--since 7d` leaves a little less than 7 days between its first and last run.
MIN_SCALED_PERIOD = timedelta(days=6)
CENT = Decimal("0.01")
# https://docs.github.com/en/billing/reference/product-usage-included, read 2026-12-24.
PLAN_INCLUDED_USD = {Plan.FREE: Decimal(12), Plan.PRO: Decimal(18), Plan.TEAM: Decimal(18),
                     Plan.ENTERPRISE: Decimal(300)}


def price(work: Work, private: bool | None, seconds: float | None = None) -> AmountV1:
    """What the job costs, or would cost had it taken `seconds`."""
    lasted = work.seconds if seconds is None else seconds
    cost = estimate_job_cost(work.job.labels, lasted, runner_name=work.job.runner_name,
                             repository_private=private) if was_read(work.job, "labels") else None
    if cost is not None and not lasted:
        cost = Decimal(0)  # A provider can have a minimum charge, but a job that never starts costs nothing.
    return AmountV1(runner_seconds=lasted, billed_minutes=rounded_minutes(lasted), estimated_cost_usd=cost,
                    cost_complete=cost is not None)


def difference(before: AmountV1, after: AmountV1) -> AmountV1:
    costs = before.estimated_cost_usd, after.estimated_cost_usd
    cost = None if costs[0] is None or costs[1] is None else costs[0] - costs[1]
    return AmountV1(runner_seconds=before.runner_seconds - after.runner_seconds,
                    billed_minutes=before.billed_minutes - after.billed_minutes,
                    estimated_cost_usd=cost, cost_complete=cost is not None)


def total(amounts: Iterable[AmountV1]) -> AmountV1:
    parts = list(amounts)
    known = [part.estimated_cost_usd for part in parts if part.estimated_cost_usd is not None]
    return AmountV1(runner_seconds=sum(part.runner_seconds for part in parts),
                    billed_minutes=sum(part.billed_minutes for part in parts),
                    estimated_cost_usd=sum(known, Decimal(0)) if known or not parts else None,
                    cost_complete=all(part.cost_complete for part in parts))


def per_30_days(amount: AmountV1, period: PeriodV1) -> AmountV1 | None:
    """None for a period too short to stand for 30 days."""
    if not is_scalable(period):
        return None
    cost = amount.estimated_cost_usd
    return AmountV1(runner_seconds=float(_scaled(amount.runner_seconds, period, Decimal(1))),
                    billed_minutes=int(_scaled(amount.billed_minutes, period, Decimal(1))),
                    estimated_cost_usd=None if cost is None else _scaled(cost, period, CENT),
                    cost_complete=amount.cost_complete)


def is_scalable(period: PeriodV1) -> bool:
    return period.last_run_at - period.first_run_at >= MIN_SCALED_PERIOD


def _scaled(value: float | Decimal, period: PeriodV1, step: Decimal) -> Decimal:
    return _monthly(Decimal(str(value)), period).quantize(step, ROUND_HALF_UP)


def _monthly(value: Decimal, period: PeriodV1) -> Decimal:
    length = period.last_run_at - period.first_run_at
    # Multiplied first: 30 days divided by the period is rarely a finite decimal.
    return value * Decimal(str(timedelta(days=30).total_seconds())) / Decimal(str(length.total_seconds()))


def dollars(cost: Decimal, complete: bool = True) -> str:
    return f"{'' if complete else 'at least '}${cost.quantize(CENT, ROUND_HALF_UP):,.2f}"


def estimate_bill(plan: Plan, works: Sequence[Work], prices: Sequence[AmountV1], period: PeriodV1,
                  private: bool | None) -> BillV1:
    """The 30-day cost of the jobs, after what the plan includes."""
    included, used, estimate = PLAN_INCLUDED_USD[plan], total(prices), None
    if private is False:
        note = f"The {plan} plan's included usage is for private repositories, so no bill is estimated."
    elif not is_scalable(period):
        note = "The runs cover fewer than 6 days, so no bill is estimated."
    elif used.estimated_cost_usd is None:
        note = "The cost of these runs is unknown, so no bill is estimated."
    else:
        covered = total(amount for work, amount in zip(works, prices, strict=True) if _is_covered(work))
        covered_cost = covered.estimated_cost_usd or Decimal(0)
        paid_in_full = _monthly(used.estimated_cost_usd - covered_cost, period)
        estimate = (max(Decimal(0), _monthly(covered_cost, period) - included)
                    + paid_in_full).quantize(CENT, ROUND_HALF_UP)
        note = (f"With the {plan} plan's {dollars(included)} of included usage, the estimated bill for 30 days is "
                f"{dollars(estimate, used.cost_complete)}. This assumes that no other repository uses the allowance, "
                "and that larger runners and other providers are paid in full.")
    return BillV1(plan=plan, included_usd=included, estimated_usd=estimate, note=note)


def _is_covered(work: Work) -> bool:
    """Included usage pays for GitHub's standard runners only."""
    return len(work.job.labels) == 1 and work.job.labels[0] in STANDARD_LABEL_SKUS
