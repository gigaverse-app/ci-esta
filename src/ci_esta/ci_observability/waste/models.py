"""What `ci-esta waste` reports."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict


class Cause(StrEnum):
    """Why runner time was avoidable. The order decides between fixes that save the same."""

    SUPERSEDED = "superseded"
    DUPLICATE_TRIGGER = "duplicate_trigger"
    SAME_CODE = "same_code"
    DOCUMENTATION_ONLY = "documentation_only"


class Plan(StrEnum):
    FREE = "free"
    PRO = "pro"
    TEAM = "team"
    ENTERPRISE = "enterprise"


class WasteModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class AmountV1(WasteModel):
    """`estimated_cost_usd` is None when no cost is known, and a lower bound without `cost_complete`."""

    runner_seconds: float
    billed_minutes: int
    estimated_cost_usd: Decimal | None
    cost_complete: bool


class PeriodV1(WasteModel):
    first_run_at: datetime
    last_run_at: datetime
    days: float


class ExampleV1(WasteModel):
    """The related run replaced the example, did the same work or came before it."""

    run_id: int
    related_run_id: int | None


class FixV1(WasteModel):
    """One cause in one workflow file. `saves` is what it adds to the fixes ranked above it."""

    rank: int
    cause: Cause
    workflow: str
    runs: int
    jobs: int
    saves: AmountV1
    examples: list[ExampleV1]
    advice: str


class GroupV1(WasteModel):
    """Jobs that are worth a look but never part of a saving."""

    key: str
    title: str
    runs: int
    jobs: int
    amount: AmountV1
    possible_minutes: int | None
    reason: str


class MissingFactV1(WasteModel):
    fact: str
    detail: str
    remedy: str | None


class BillV1(WasteModel):
    plan: Plan
    included_usd: Decimal
    estimated_usd: Decimal | None
    note: str


class WasteReportV1(WasteModel):
    schema_version: Literal["ci-esta/run-waste/v1"] = "ci-esta/run-waste/v1"
    repository: str
    private: bool | None
    default_branch: str | None
    period: PeriodV1
    runs: int
    jobs: int
    unfinished_runs: int
    unbilled_runs: int
    used: AmountV1
    used_30_days: AmountV1 | None
    fixes: list[FixV1]
    saving: AmountV1
    saving_30_days: AmountV1 | None
    limits: list[str]
    worth_a_look: list[GroupV1]
    missing: list[MissingFactV1]
    bill: BillV1 | None
