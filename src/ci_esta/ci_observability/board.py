"""
The sticky's visible page: one board, from the moment CI starts until it has finished.

While CI runs the page holds only facts that stay true until the next edit: how long CI usually
takes, which tests and lanes were planned, and why. It never shows time passed or time left. When CI has
finished, the same page shows the verdict, one clock for the whole run, the jobs that set its
length, and what each lane did.

Every picture is a small static SVG from `docs/assets/board`, stretched by its HTML width: GitHub
strips styles from comments but keeps `width`. Every row says in words what its picture shows. Only
the badges under the banner carry run data in their address, and only counts, times and cost.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from functools import cached_property
from statistics import median
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from ci_esta.ci_observability import brand
from ci_esta.ci_observability.efficiency import pool_shard_ceiling_seconds, reused_lanes, unchecked_reuses
from ci_esta.ci_observability.job_names import job_family
from ci_esta.ci_observability.lane_decisions import LANES_EXTENSION, LaneDecision, LaneRecord, lane_jobs
from ci_esta.ci_observability.markdown import literal
from ci_esta.ci_observability.models import (
    CiObservabilityReportV1,
    CollectionStatus,
    ObservedGateV1,
    ObservedJobV1,
    TimingStatus,
)
from ci_esta.ci_observability.prediction import PREDICTION_EXTENSION, Prediction
from ci_esta.measurements import ReuseMeasurement, ShardPoolMeasurement
from ci_esta.timing import format_duration

Record = TypeVar("Record", bound=BaseModel)

FAILED = frozenset({"failure", "error", "timed_out", "startup_failure", "action_required"})
#: Jobs drawn on the board before the rest are left to the Checks fold.
DRAWN_JOBS = 6
#: Lanes named on the board before the rest are counted.
NAMED_LANES = 12
#: Further lane and shard names listed in a sentence before the rest are counted.
LISTED_NAMES = 40
#: A strip's blocks add up to this share of the row, so rounding never wraps the last one.
FULL_WIDTH = 99.4
#: Runner waits and shard imbalance are worth a line from these shares of the run.
QUEUE_SHARE, HEADROOM_SHARE, TAIL_RATIO = 0.2, 0.1, 1.5
LANE = "A lane is a check that can rest: if matching inputs passed it earlier, that result counts."
#: Why a lane's earlier result could not be reused, by the reason codes of `resolve-lane-evidence`.
REASONS = {
    "receipt_mismatch": "its inputs or check scope differed from the last pass",
    "inputs_mismatch_local": "its inputs or check scope differed from the last pass",
    "job_not_successful": "it has no earlier pass to reuse",
    "job_not_in_run": "it has no earlier pass to reuse",
    "missing_receipt": "its earlier pass left no proof of what it checked",
    "no_pr_runs": "this pull request has no earlier pass to reuse",
    "no_default_branch_runs": "the default branch has no recent pass to reuse",
    "no_merged_pr": "no merged pull request has a pass to reuse",
    "expired_candidates": "the earlier runs were too old to check",
    "revoked_by_older_rerun": "a rerun withdrew its earlier pass",
    "contradicted_pr_evidence": "it failed in a recent run of this pull request",
    "contradicted_default_branch": "it failed in a recent run of the default branch",
    "permission_denied": "the workflow token lacked permission to search for an earlier pass",
    "rate_limited": "GitHub's rate limit stopped the search for an earlier pass",
    "api_limit_exceeded": "the search for an earlier pass reached its request limit",
    "job_inspection_limit": "the search for an earlier pass reached its job limit",
    "reuse_disabled": "reuse is switched off for this run",
}


class State(StrEnum):
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"
    #: Neither proven: cancelled, unfinished, or not known. The headline states the fact and the page takes no colour.
    NEUTRAL = "neutral"


@dataclass(frozen=True)
class Verdict:
    """What the headline says. The outcome and the time are the owner's own: with no time known, none is said."""

    state: State
    owner: str
    outcome: str
    at: float | None = None

    def __str__(self) -> str:
        return f"{self.owner} {self.outcome}{at(self.at)}"


#: What happened to a job, a required check or a run, by GitHub's word for it.
ENDINGS = {"success": "passed", "failure": "failed", "error": "failed", "timed_out": "timed out", "cancelled": "was cancelled",
           "skipped": "was skipped", "startup_failure": "could not start"}


def ending(conclusion: str | None) -> str:
    return ENDINGS.get(conclusion or "", "did not pass")


def at(seconds: float | None) -> str:
    return f" at {duration(seconds)}" if seconds is not None else ""


def duration(seconds: float) -> str:
    return format_duration(seconds, rounded=True).removesuffix(" 0s")


def count(number: int, noun: str) -> str:
    return f"{number:,} {noun}{'' if number == 1 else 's'}"


def short(name: str) -> str:
    """A reusable workflow's job repeats its caller's name, and a skipped matrix keeps its template: say neither."""
    caller, _, job = name.partition(" / ")
    said = re.sub(r"\$\{\{.*?\}\}", "…", job if job.startswith(caller) else name)
    return said if len(said) <= 120 else said[:119] + "…"


def listed(names: Iterable[str], limit: int) -> str:
    """Names as text, the first ones in full and the rest counted."""
    said = [literal(short(name)) for name in names]
    return ", ".join(said[:limit]) + (f" and {len(said) - limit:,} more" if len(said) > limit else "")


def image(name: str, width: int | str, height: int | None = None, alt: str = "") -> str:
    size = f' height="{height}"' if height is not None else ""
    return f'<img src="{brand.ASSETS_URL}/board/{name}.svg" width="{width}"{size} align="absmiddle" alt="{literal(alt)}">'


def icon(kind: str, alt: str = "") -> str:
    says = {"ran": "passed", "skipped": "not run", "next": "not reused", "undecided": "not decided yet"}
    return image(f"i-{kind}", 16, alt=alt or says.get(kind, kind))


def table_row(words: str, picture: str = "") -> str:
    return f'<tr><td width="100%">{words}{f"<br>{picture}" if picture else ""}</td></tr>'


def _share(seconds: float, scale: float) -> float:
    return seconds / scale * FULL_WIDTH


def strip(parts: Iterable[tuple[str, float, float]], scale: float, height: int, *, empty: str = "gap", rest: str = "") -> str:
    """Blocks on the shared clock; every width is seconds over the clock's scale."""
    blocks, at = "", 0.0
    for name, start, end in parts:
        if _share(start - at, scale) > 0.2:
            blocks += image(empty, f"{_share(start - at, scale):.1f}%", height)
        else:
            start = at
        if end > start:
            blocks += image(name, f"{max(_share(end - start, scale), 0.8):.1f}%", height)
            at = end
    if _share(scale - at, scale) > 1:
        blocks += image(rest or empty, f"{_share(scale - at, scale):.1f}%", height)
    return blocks


def _ruler(scale: float) -> str:
    step = next((n for n in (1, 2, 5, 10, 15, 30, 60) if scale / 60 / n <= 8), None)
    if step is None:
        return ""
    blocks = ""
    for minute in range(0, int(scale // 60) + 1, step):
        width = _share(min((minute + step) * 60, scale) - minute * 60, scale)
        # A narrow last block would cut its label.
        blocks += image(f"min-{minute}" if width > 7 else "clear", f"{width:.1f}%", 14, f"{minute}m " if minute else "0 ")
    return blocks


@dataclass(frozen=True)
class LaneRow:
    """One lane: what was decided, joined with the job that carries it."""

    decision: LaneDecision
    job: ObservedJobV1 | None
    unselected: bool = False

    @property
    def outcome(self) -> str:
        if self.job is None:
            return "undecided" if self.decision.decision == "execute" else "rested"
        if self.job.conclusion == "skipped" or self.decision.decision == "reused" and self.job.status != "completed" and self.job.wall_seconds is None:
            return "rested" if self.decision.decision == "reused" else "skipped"
        return "ran"

    @property
    def why(self) -> str:
        code = self.decision.reason_code
        if code is None:
            return "no reason was recorded" if self.decision.decision == "execute" else ""
        return REASONS.get(code) or f"reuse was refused: {literal(code.replace('_', ' '))}"

    @property
    def proof(self) -> str:
        """The earlier pass this lane rests on, and what it took then: never a promised saving."""
        source = self.decision.source
        if source is None:
            return "matching inputs passed earlier"
        # The address comes from an artifact: only a GitHub run page may become a link.
        safe = source.job_url if (source.job_url or "").startswith("https://github.com/") and not set(source.job_url or "") & set("\"'<> \n") else None
        passed = f'<a href="{safe}">passed earlier</a>' if safe else "passed earlier"
        took = f", and took {duration(source.duration_seconds)} of runner time then" if source.duration_seconds else ""
        return f"matching inputs {passed}{took}"


class Board:
    def __init__(self, report: CiObservabilityReportV1, *, planned: bool = False, brief: bool = False) -> None:
        self.report = report
        #: Names given in full before the rest are counted: rows, and lists in a sentence.
        self.rows, self.names = (3, 1) if brief else (NAMED_LANES, LISTED_NAMES)
        #: Written before CI could have finished: this is the start or the plan page whatever has ended.
        self.planned = planned
        self.prediction = self._recorded(Prediction, PREDICTION_EXTENSION)
        self.record = self._recorded(LaneRecord, LANES_EXTENSION)
        gates, jobs = report.required_gates, report.latest_attempt_jobs
        self.bad = [gate for gate in gates if gate.conclusion not in (None, "success")]
        self.passed = bool(gates) and all(gate.conclusion == "success" for gate in gates)
        #: How GitHub says the whole run ended; None when it had not, or an older report did not record it.
        self.concluded = report.extensions.get("ci-esta.run-conclusion")
        self.ran = [job for job in jobs if job.wall_seconds is not None and job.timing_status is TimingStatus.COMPLETE]
        self.skipped = [job for job in jobs if job.conclusion == "skipped"]

    def _recorded(self, model: type[Record], key: str) -> Record | None:
        value = self.report.extensions.get(key)
        try:
            return None if value is None else model.model_validate(value)
        except ValidationError:
            return None  # An unreadable optional record must never cost the reader the report.

    def gate_seconds(self, gate: ObservedGateV1) -> float | None:
        """When a required check finished, on this attempt's clock."""
        rerun = self.report.provenance.run_attempt > 1
        if gate.conclusion == "skipped":
            return None
        return gate.elapsed_from_run_start_seconds if rerun else gate.elapsed_from_creation_seconds

    @cached_property
    def verdict(self) -> Verdict:
        """The one outcome the page leads with. Whoever writes last may be the last to write, so only a start or plan page says "running"."""
        report, first, run = self.report, self.first_failure, self.concluded
        if self.planned:
            return Verdict(State.RUNNING, "CI", "is running")
        if first is not None and not self.passed:
            # Which failure came first is known only when every one has a time and none can still turn up.
            known = all(job.end_offset_seconds is not None for job in self.failed) and not (run and report.unfinished_jobs)
            return Verdict(State.FAILED, "First job" if known else "A job", ending(first.conclusion), first.end_offset_seconds)
        if gate := self._first_check(FAILED):
            return Verdict(State.FAILED, "Required check", ending(gate.conclusion), self.gate_seconds(gate))
        if run in FAILED and not self.passed:
            return Verdict(State.FAILED, "CI", ending(run))
        if run == "cancelled":
            return Verdict(State.NEUTRAL, "CI", ending(run))
        if self.passed:
            clean = report.latest_attempt_jobs and not report.unfinished_jobs and run in (None, "success") and all(
                job.conclusion in (None, "success", "skipped", "neutral") for job in report.latest_attempt_jobs)
            return Verdict(State.PASSED if clean else State.NEUTRAL, self._all_checks, "passed", self.seconds)
        if gate := self._first_check({"cancelled"}):
            return Verdict(State.NEUTRAL, "Required check", ending(gate.conclusion), self.gate_seconds(gate))
        if report.collection_status is CollectionStatus.UNAVAILABLE:
            return Verdict(State.NEUTRAL, "No timing", "for this run")
        # GitHub lists a job only once it can start, so a check missing from a run's own report may still come.
        early = not report.latest_attempt_jobs or "ci-esta.publisher-job-id" in report.extensions and any(
            gate.conclusion is None for gate in report.required_gates)
        open_ = not run and (report.unfinished_jobs or early)
        return Verdict(State.NEUTRAL, "CI", "had not finished" if open_ else "finished, but no required check proves a pass")

    def _first_check(self, conclusions: Collection[str]) -> ObservedGateV1 | None:
        ended = [gate for gate in self.bad if gate.conclusion in conclusions]
        return min(ended, key=lambda gate: (self.gate_seconds(gate) is None, self.gate_seconds(gate) or 0), default=None)

    @property
    def _all_checks(self) -> str:
        return "Required check" if len(self.report.required_gates) == 1 else "All required checks"

    @property
    def state(self) -> State:
        return self.verdict.state

    @cached_property
    def seconds(self) -> float | None:
        """When the last required check ended, of those that did not pass if any; None unless all their times are known."""
        ends = [self.gate_seconds(gate) for gate in (self.bad or (self.report.required_gates if self.passed else []))]
        return None if None in ends else max((end for end in ends if end is not None), default=None)

    @cached_property
    def length(self) -> float | None:
        """How much of the run the clock draws; never printed, because the last job listed need not be the end of it."""
        return self.seconds or max((job.end_offset_seconds or 0 for job in self.ran), default=None)

    @cached_property
    def path(self) -> list[str]:
        analysis = self.report.critical_path
        return analysis.observed_path if analysis is not None and analysis.status == "complete" else []

    @cached_property
    def scale(self) -> float:
        ends = [job.end_offset_seconds or 0 for job in self.ran]
        return max(self.length or 0, self._bracket[1], *ends, 1) * 1.02

    @cached_property
    def pools(self) -> list[ShardPoolMeasurement]:
        return [item for item in self.report.measurements if isinstance(item, ShardPoolMeasurement)]

    # ---- lanes

    @cached_property
    def lanes(self) -> list[LaneRow]:
        """The reuse this report has proof of, and every recorded decision that does not contradict it."""
        recorded = self.record.lanes if self.record is not None else []
        told = {lane.key for lane in recorded if lane.decision == "reused"}
        proven = {lane.lane: lane for lane in reused_lanes(self.report) if lane.lane not in told}
        decisions = [*(lane for lane in recorded if lane.key not in proven), *(
            LaneDecision.model_validate({"key": lane.lane, "job_name": lane.job, "decision": "reused", "reason_code": None, "source": {
                "run_id": lane.source_run_id, "run_attempt": lane.source_attempt, "duration_seconds": lane.source_seconds, "completed_at": None,
                "job_url": f"https://github.com/{self.report.provenance.repository}/actions/runs/{lane.source_run_id}"
                           f"/job/{lane.source_job_id}"}}) for lane in proven.values())]
        found = [lane_jobs(decision.job_name, self.report.latest_attempt_jobs) for decision in decisions]
        return [
            LaneRow(decision, jobs[0] if len(jobs) == 1 else None, unselected=self._is_unselected(decision))
            for decision, jobs in zip(decisions, found, strict=True)
        ]

    def _lane_selection_map(self) -> dict[str, bool]:
        section = self.report.lane_selection
        if section is None:
            return {}
        plan = section.get("plan") if isinstance(section, dict) else getattr(section, "plan", None)
        lanes = plan.get("lanes") if isinstance(plan, dict) else getattr(plan, "lanes", None)
        if not isinstance(lanes, dict):
            return {}
        return {name: selected for name, selected in lanes.items() if isinstance(name, str) and isinstance(selected, bool)}

    def _is_unselected(self, decision: LaneDecision) -> bool:
        """Whether a lane or work selection artifact explicitly marks this lane unaffected."""
        candidates = (decision.key, decision.job_name, job_family(decision.job_name))
        planned = self._lane_selection_map()
        for key in candidates:
            if key in planned:
                return planned[key] is False
        if self.report.work_selection is not None:
            work = {item.name: item.decision for item in self.report.work_selection.decisions}
            for key in candidates:
                if key in work:
                    return work[key] == "unaffected"
        return False

    @cached_property
    def lane_counts(self) -> tuple[int, int]:
        return (
            sum(lane.outcome == "rested" for lane in self.lanes),
            sum(lane.outcome == "skipped" for lane in self.lanes),
        )

    def lane_summary(self, *, running: bool = False, with_noun: bool = False) -> str:
        """How many lanes rested and how many were skipped, for board headers and folds."""
        rested, skipped = self.lane_counts
        total = count(len(self.lanes), "lane") if with_noun else str(len(self.lanes))
        verb = "can rest" if running else "rested"
        if self.record is None:
            return f"{count(rested, 'lane') if with_noun else rested} {verb}"
        if skipped:
            return f"{rested} {verb}, {skipped} skipped of {total}"
        lead = (rested or "none") if running else rested
        return f"{lead} of {total} {verb}"

    @property
    def unchecked(self) -> str:
        claims = unchecked_reuses(self.report)
        return f"{count(claims, 'claimed reuse')} {'not confirmed yet' if self.planned else 'could not be checked'}" if claims else ""

    def lane_rows(self) -> list[str]:
        lanes = self.lanes
        unchecked = self.unchecked
        if not lanes:
            asked = any(isinstance(item, ReuseMeasurement) for item in self.report.measurements)
            if self.record is None and (self.state is State.RUNNING or not asked):
                return [table_row(f"<b>Lanes:</b> {unchecked}. {LANE}")] if unchecked else []
            says = f"{unchecked}." if unchecked else "no lane was checked for an earlier pass." if self.record is not None else (
                "none rested. This run did not record why.")
            return [table_row(f"<b>Lanes:</b> {says} {LANE}")]
        running = self.state is State.RUNNING
        known = self.lane_summary(running=running)
        known += f", {unchecked}" if unchecked else ""
        order = ("rested", "ran", "undecided", "skipped")
        shown = sorted(lanes, key=lambda lane: order.index(lane.outcome))[:self.rows]
        rest = listed((lane.decision.job_name for lane in lanes if lane not in shown), self.names)
        more = f" Also: {rest}." if rest else ""
        return [table_row(f"<b>Lanes: {known}.</b> {LANE}{more}"),
                *(self._planned_lane(lane) if running else self._finished_lane(lane) for lane in shown)]

    @staticmethod
    def _skipped_words(lane: LaneRow, *, bold: bool) -> str:
        if lane.unselected:
            return "<b>skipped</b> (not affected by this change)" if bold else "skipped (not affected by this change)"
        # GitHub records that a job was skipped, never which condition did it.
        return "<b>not run</b> (skipped)" if bold else "not run (skipped)"

    def _planned_lane(self, lane: LaneRow) -> str:
        kind, words = {
            "rested": ("rested", f"rests: {lane.proof}"),
            "ran": ("next", f"not reused: {lane.why}"),
            "skipped": ("skipped", self._skipped_words(lane, bold=False)),
            "undecided": ("undecided", f"cannot rest: {lane.why}"),
        }[lane.outcome]
        return table_row(f"{icon(kind)} <b>{literal(short(lane.decision.job_name))}</b> · {words}")

    def _finished_lane(self, lane: LaneRow) -> str:
        name, job = f"<b>{literal(short(lane.decision.job_name))}</b>", lane.job
        if lane.outcome == "undecided":
            return table_row(f"{icon('undecided')} {name} · could not be matched to one job, so whether it ran is unknown")
        if lane.outcome == "ran" and job not in self.ran:
            # A missing clock changes no conclusion, and an open job's time so far would go stale.
            assert job is not None, "a lane without a job did not run"
            ended = "had not finished" if job.status != "completed" else f"{ending(job.conclusion)}, run time unknown"
            return table_row(f"{self.job_icon(job)} {name} · {ended}")
        if lane.outcome == "ran" and job is not None:
            because = f"ran: {lane.why}" if lane.decision.decision == "execute" else "ran, although a pass could be reused"
            return table_row(f"{self.job_icon(job)} {name} · {self._took(job)}, {because}", self._track(job))
        if lane.outcome == "rested":
            return table_row(f"{icon('rested')} {name} · <b>rested</b>: {lane.proof}")
        return table_row(f"{icon('skipped')} {name} · {self._skipped_words(lane, bold=True)}")

    # ---- tests

    def test_rows(self) -> list[str]:
        files = self.selected_files
        shards = [shard for pool in self.pools for shard in pool.shards]
        failed = [str(shard.index) for shard in shards if shard.exit_code != 0]
        facts = []
        if files is not None:
            selected, total = files
            facts.append(f"<b>Tests: {f'all {total:,}' if selected == total else f'{selected:,} of {total:,}'} files selected</b>")
        if shards and self.state is not State.RUNNING:
            facts.append(f"{'' if facts else 'Tests: '}{count(len(shards), 'shard')} ran"
                         + (f", shard{'s' if len(failed) > 1 else ''} {listed(failed, self.names)} failed" if failed else ""))
        rows = [table_row(", ".join(facts) + ".")] if facts else []
        if left_out := self.unselected_test_lanes:
            rows.append(table_row(f"<b>Not selected for this change:</b> {listed(left_out, self.names)}."))
        return rows + self._work_rows()

    @property
    def selected_files(self) -> tuple[int, int] | None:
        section = self.report.test_selection
        if section is not None:
            explanation = section.get("explanation") if isinstance(section, dict) else section.explanation.model_dump()
            if isinstance(explanation, dict) and isinstance(selected := explanation.get("selected"), int) \
                    and isinstance(total := explanation.get("total"), int):
                return selected, total
        return None

    @property
    def unselected_test_lanes(self) -> list[str]:
        return sorted(name for name, selected in self._lane_selection_map().items() if not selected)

    def _work_rows(self) -> list[str]:
        """A native selector's decisions, such as Bun's: it names its work and says why itself."""
        plan = self.report.work_selection
        if plan is None:
            return []
        rows = []
        for item in plan.decisions[:self.rows]:
            execution = item.execution
            ran = (f", {len(execution.executed_files):,} of {execution.total_files:,} files ran"
                   if execution is not None and execution.executed_files is not None else "")
            kind, says = {"reused": ("rested", "<b>rested</b> on a matching receipt"),
                          "unaffected": ("skipped", "<b>not needed</b>"),
                          "run": ("next", "<b>selected</b>")}[item.decision]
            if execution is not None and execution.status in ("passed", "failed"):
                kind = {"passed": "ran", "failed": "failed"}[execution.status] if item.decision == "run" else kind
            elif item.decision == "run" and self.state is not State.RUNNING:
                matched = lane_jobs(item.name, self.report.latest_attempt_jobs)
                if len(matched) == 1 and matched[0].status == "completed":
                    kind = "failed" if matched[0].conclusion in FAILED else "ran" if matched[0].conclusion == "success" else "skipped"
            rows.append(table_row(f"{icon(kind)} <b>{literal(item.name)}</b> · {says}{ran}: {literal(item.reason[:300])}"))
        rest = len(plan.decisions) - len(rows)
        return rows + ([table_row(f"{count(rest, 'more decision')} in the Test plan below.")] if rest else [])

    # ---- jobs

    def job_icon(self, job: ObservedJobV1) -> str:
        kind = "failed" if job.conclusion in FAILED else "ran" if job.conclusion == "success" else "skipped"
        return icon(kind, "not finished" if job.status != "completed" else "" if job.conclusion == "skipped" else ending(job.conclusion))

    def _took(self, job: ObservedJobV1) -> str:
        assert job.wall_seconds is not None, "only timed jobs are drawn"
        ended = {"success": "", "failure": ""}.get(job.conclusion or "", f" ({literal((job.conclusion or 'unknown').replace('_', ' '))})")
        return f"<b>{duration(job.wall_seconds)}</b>{ended}"

    def _track(self, job: ObservedJobV1) -> str:
        start, end, queued = job.start_offset_seconds, job.end_offset_seconds, job.queued_offset_seconds
        if start is None or end is None:
            return ""
        kind = "failed" if job.conclusion in FAILED else "finish" if job.name in self.path else "ran"
        waited = [("wait", queued, start)] if queued is not None and start - queued >= 1 else []
        return strip([*waited, (kind, start, end)], self.scale, 16)

    @cached_property
    def failed(self) -> list[ObservedJobV1]:
        return [job for job in self.report.latest_attempt_jobs if job.conclusion in FAILED]

    @cached_property
    def first_failure(self) -> ObservedJobV1 | None:
        return min(self.failed, key=lambda job: (job.end_offset_seconds is None, job.end_offset_seconds, job.name), default=None)

    def link(self, job: ObservedJobV1) -> str:
        source = self.report.provenance
        return (f'<a href="https://github.com/{source.repository}/actions/runs/{job.source_run_id or source.run_id}'
                f'/job/{job.job_id}">{literal(short(job.name))}</a>')

    @cached_property
    def laned(self) -> set[int]:
        return {lane.job.job_id for lane in self.lanes if lane.job is not None}

    @cached_property
    def drawn(self) -> tuple[list[ObservedJobV1], list[ObservedJobV1], bool]:
        """The jobs with a row of their own here, the ones left out, and whether the rows are the ones that mattered."""
        others = [job for job in self.ran if job.job_id not in self.laned or job.conclusion in FAILED]
        # A long chain keeps the required check it ends in.
        last = max(self.report.required_gates, key=lambda gate: self.gate_seconds(gate) or 0, default=None)
        # Without a dependency graph no job is known to have set the finish time: show the longest.
        key = [job for job in others if job.name in self.path or job.conclusion in FAILED]
        ranked = sorted(key or others, key=lambda job: (
            job is not self.first_failure, not key or last is None or job.job_id != last.observed_job_id, job.name not in self.path, -(job.wall_seconds or 0), job.name))
        shown = sorted(ranked[:DRAWN_JOBS], key=lambda job: (job.start_offset_seconds or 0, job.name))
        return shown, [job for job in others if job not in shown], bool(key)

    def job_rows(self) -> list[str]:
        shown, rest, key = self.drawn
        if not shown:
            return []
        broken = sum(job.conclusion in FAILED for job in rest)
        spent = f"How the {duration(self.seconds)} were spent." if self.state is State.FAILED and self.seconds else "What set the finish time."
        title = spent if self.path else "Failed jobs." if key else "Longest jobs."
        # A lane on the path has its own row further down, so the rows here are then not the whole chain.
        below = [job for job in self.ran if job.job_id in self.laned and job.name in self.path and job not in shown]
        chain = ""
        if below:
            names = " and ".join(literal(short(job.name)) for job in below)
            chain = f" The lane{'s' if len(below) > 1 else ''} {names}, below, {'were' if len(below) > 1 else 'was'} part of it."
        elif self.path and {job.job_id for job in shown} == {job.job_id for job in self.ran if job.name in self.path}:
            chain = " Each job waited for the one above."
        where = "ran alongside" if alongside(rest, shown) else "is not shown" if len(rest) == 1 else "are not shown"
        more = f" {count(len(rest), 'other job')} {where}{f', {broken} of them failed' if broken else ''}." if rest else ""
        return [table_row(f"<b>{title}</b>{chain}{more}"), *(
            table_row(f"{self.job_icon(job)} <b>{literal(short(job.name))}</b> · {self._about(job)}", self._track(job))
            for job in shown)]

    def _about(self, job: ObservedJobV1) -> str:
        step = failed_step(job) if job is not self.first_failure else None
        waited = job.queue_seconds or 0
        return (self._took(job) + (f", failed at <code>{literal(step)}</code>" if step else "")
                + (f", waited {duration(waited)}" if waited >= 10 else ""))

    # ---- words

    def headline(self) -> str:
        if self.state is State.RUNNING:
            if self.late:
                return "CI is taking longer than usual"
            return f"{self.verdict}. {self.prediction.summary_text()}" if self.usual else str(self.verdict)
        if self.state is State.PASSED:
            return f"Passed in {duration(self.seconds)}" if self.seconds is not None else "Passed"
        return str(self.verdict)

    @property
    def usual(self) -> str | None:
        return self.prediction.range_text() if self.prediction is not None else None

    @property
    def late(self) -> bool:
        source = self.report.provenance
        start = source.workflow_run_started_at if source.run_attempt > 1 else source.workflow_created_at
        return bool(self.prediction and start and self.prediction.is_exceeded(run_started_at=start, observed_at=source.observed_at))

    def _failure(self) -> str | None:
        """The failed job a failed page leads with, and the step to open."""
        first = self.first_failure
        if first is None or self.passed:
            return None
        step = failed_step(first)
        return self.link(first) + (f", at step <code>{literal(step)}</code>." if step else ".")

    def _checks(self) -> str | None:
        """How the required checks ended, each in its own words and at its own time, where the headline has not said it."""
        first, bad = self.first_failure, self.bad
        if self.passed:
            return f"{self._all_checks} passed{at(self.seconds)}." if self.verdict.owner == "CI" else None
        if first is None or self.seconds is None and len(bad) > 1:
            each = [f"{literal(short(gate.display_name))} {ending(gate.conclusion)}{at(self.gate_seconds(gate))}" for gate in bad]
            return ", ".join(each[:DRAWN_JOBS]) + (f" and {len(each) - DRAWN_JOBS} more did not pass" if len(each) > DRAWN_JOBS else "") + "." if each else None
        last = max(bad, key=lambda gate: self.gate_seconds(gate) or 0, default=None)
        if last is None or last.observed_job_id == first.job_id:
            return None
        which = "Required check" if len(bad) == 1 else f"The last of {len(bad)} required checks that did not pass"
        after = self.seconds - self.verdict.at if self.seconds is not None and self.verdict.at is not None else -1
        return f"{which} {ending(last.conclusion)}{f' {duration(after)} later' if after >= 0 else at(self.seconds)}."

    def _others(self) -> str | None:
        """Jobs that did not pass and that nothing above has named."""
        if self.state is State.FAILED and self.failed:
            return None
        gates = {gate.observed_job_id for gate in self.report.required_gates}
        jobs = self.failed or [job for job in self.report.latest_attempt_jobs
                               if job.conclusion == "cancelled" and job.job_id not in gates and self.concluded != "cancelled"]
        if not jobs:
            return None
        who = self.link(self.first_failure or jobs[0]) + (f" and {count(len(jobs) - 1, 'other job')}" if len(jobs) > 1 else "")
        endings = {ending(job.conclusion) for job in jobs}
        how = endings.pop() if len(endings) == 1 else "did not pass"
        but = "" if not self.passed else ", but it is not a required check" if len(jobs) == 1 else ", but none is a required check"
        return f"⚠️ {who} {how if len(jobs) == 1 else how.replace('was', 'were')}{but}."

    def _run(self) -> str | None:
        """What GitHub says of the whole run, when the jobs it listed do not account for it."""
        jobs, run = self.report.unfinished_jobs, self.concluded
        if jobs:
            who = literal(short(jobs[0].name)) + (f" and {count(len(jobs) - 1, 'other job')}" if len(jobs) > 1 else "")
            return (f"CI ended ({literal(str(run))}), but GitHub had not reported how {who} ended when this was written."
                    if run else f"{who} had not finished when this was written.")
        if self.failed or run in (None, "success") or any(gate.conclusion in FAILED for gate in self.bad):
            return None
        return "No listed job failed. A newer push usually cancels the run before it." if run == "cancelled" else (
            f"CI ended ({literal(str(run))}), and no listed job explains it.")

    def _unproven(self) -> str | None:
        """Why no required check speaks for this run."""
        gates, unfinished = self.report.required_gates, {job.job_id for job in self.report.unfinished_jobs}
        missing = listed((gate.display_name for gate in gates if not gate.matched), DRAWN_JOBS)
        waiting = listed((gate.display_name for gate in gates if gate.matched and gate.conclusion is None
                          and gate.observed_job_id not in unfinished), DRAWN_JOBS)
        return " ".join([*(["CI-esta was not told which check is required."] if not gates else []),
                         *([f"Required check not found: {missing}."] if missing else []),
                         *([f"Required check without a result when this was written: {waiting}."] if waiting else [])]) or None

    def lead(self) -> list[str]:
        """The lines under the headline: what it rests on, then at most one thing worth knowing."""
        if self.state is State.RUNNING:
            return [literal(self.prediction.basis_text()) if self.prediction else "No prediction yet."]
        if self.report.collection_status is CollectionStatus.UNAVAILABLE:
            return [literal(error) for error in self.report.collection_errors]
        if self.state is not State.PASSED:
            stopped = self.verdict.owner == "CI" and self.concluded == "cancelled"
            facts = [" ".join(line for line in (self._failure(), self._checks()) if line), self._others(), self._run(),
                     None if stopped else self._unproven()]
        elif self.prediction and self.usual and self.seconds is not None:
            facts = [f"<b>{self._pace()}</b> At least 8 in 10 of the last {self.prediction.sample} passing PR runs took {self.usual} to the required check."]
        else:
            facts = [f"Timed to the {'last ' if len(self.report.required_gates) > 1 else ''}required check."] if self.seconds is not None else []
        return [line for line in [*facts, self._noticed() if self.state is not State.NEUTRAL else None] if line]

    def _pace(self) -> str:
        """How this run compares with the usual range. Only a passed run is compared."""
        low, high = self._bracket
        assert self.seconds is not None and high
        return "Slower than usual." if self.seconds > high else "Faster than usual." if self.seconds < low else "The usual time."

    @property
    def _bracket(self) -> tuple[float, float]:
        """The usual range drawn under a passed run's clock; zeros when there is none to compare with."""
        usual = self.prediction if self.state is State.PASSED else None
        return (usual.low_seconds or 0, usual.high_seconds or 0) if usual is not None else (0, 0)

    def _noticed(self) -> str | None:
        """A measured fact worth a look. It states time spent and never promises a saving."""
        total = self.length
        if not total:
            return None
        for pool in self.pools:
            good = [shard.seconds for shard in pool.shards if shard.exit_code == 0]
            bad = {shard.index: shard.seconds for shard in pool.shards if shard.exit_code != 0}
            if self.state is State.FAILED and bad and len(good) > 1:
                index, slowest = max(bad.items(), key=lambda item: item[1])
                if slowest > 2 * median(good) and slowest - median(good) >= HEADROOM_SHARE * total:
                    return (f"🔍 <b>Worth a look:</b> failed shard {index} ran <b>{duration(slowest)}</b>, "
                            f"while the ones that passed took about {duration(median(good))}.")
        facts = []
        queued = sum(job.queue_seconds or 0 for job in self.ran if job.name in self.path)
        if self.seconds and queued >= QUEUE_SHARE * total:
            facts.append(f"<b>{duration(queued)}</b> of the {duration(total)} was spent in the runner queue (the dots)")
        for pool in self.pools if self.state is State.PASSED else []:
            times = [shard.seconds for shard in pool.shards]
            headroom = pool_shard_ceiling_seconds(pool) or 0
            if max(times) >= TAIL_RATIO * median(times) > 0 and headroom >= HEADROOM_SHARE * total:
                facts.append(f"one of {len(times)} test shards ran {max(times) / median(times):.1f}× as long as the typical one "
                             f"({duration(headroom)} of shard headroom)")
                break
        return "💡 <b>Worth knowing:</b> " + ", and ".join(facts) + "." if facts else None

    # ---- the page

    def _clock(self) -> str:
        assert self.length is not None, "the clock needs a job that ran"
        kind = {State.PASSED: "clock-pass", State.FAILED: "clock-fail"}.get(self.state, "clock-unknown")
        top = strip([(kind, 0, self.length)], self.scale, 26, empty="clear")
        middle, (low, high) = "", self._bracket
        if high:
            label = "usual-label" if _share(low, self.scale) > 15 else "clear"
            middle = "<br>" + strip([("usual", low, high)], self.scale, 12, empty=label, rest="clear")
        return f"{top}{middle}<br>{_ruler(self.scale)}"

    def _legend(self, body: str) -> str:
        path = [job for job in self.ran if job.name in self.path]
        blue = [job for job in self.ran if (job in self.drawn[0] or job.job_id in self.laned) and job not in path and job not in self.failed]
        says = (("finish", "set the finish time"), ("ran", "ran alongside" if path and alongside(blue, path) else "ran"),
                ("failed", "failed"), ("wait", "waited for a runner"))
        used = [f"{image(name, 22)} {words}" for name, words in says if f"/{name}.svg" in body]
        return f"<sub>{' &nbsp; '.join(used)}</sub>" if used else ""

    def _badges(self) -> list[str]:
        """The run at a glance. Each badge is a figure this page knows; one it does not know is left out."""
        files, cost = self.selected_files, self.report.runner_cost
        selected = [brand.badge("selected", f"{files[0]:,} / {files[1]:,} files", brand.BLUE)] if files else []
        if self.state is State.RUNNING:
            usual = [brand.badge("usual time", self.usual, brand.GREY)] if self.usual and not self.late else []
            return [brand.badge("CI gates", "running", brand.AMBER), *usual, *selected]
        if self.state is State.PASSED:
            verdict = ("CI gates passed", duration(self.seconds)) if self.seconds is not None else ("CI gates", "passed")
        elif self.state is State.FAILED:
            timed = self.verdict.at is not None
            verdict = (f"{self.verdict.owner} {self.verdict.outcome} at", duration(self.verdict.at)) if timed else (self.verdict.owner, self.verdict.outcome)
        else:
            verdict = ("CI", "not confirmed")
        color = {State.PASSED: brand.GREEN, State.FAILED: brand.RED}.get(self.state, brand.AMBER)
        badges = [brand.badge(*verdict, color), *selected]
        if self.report.collection_status is CollectionStatus.UNAVAILABLE:
            return badges
        partial = " so far" if self.report.unfinished_jobs else ""
        badges.append(brand.badge("executed" + partial, count(len(self.ran), "job"), brand.BLUE))
        rested, skipped = self.lane_counts
        lane_total = count(len(self.lanes), "lane")
        badges.append(brand.badge("reused" + partial, f"{rested} / {lane_total}" if self.record is not None else count(rested, "lane"), brand.BLUE))
        if skipped:
            badges.append(brand.badge("skipped" + partial, f"{skipped} / {lane_total}" if self.record is not None else count(skipped, "lane"), brand.BLUE))
        badges.append(brand.badge("runner" + partial, duration(cost.raw_runner_seconds), brand.GREY))
        if (usd := cost.estimated_cost_usd) is not None:
            badges.append(brand.badge("est. cost" + partial, "under $0.01" if 0 < usd < Decimal("0.01") else f"${usd:,.2f}", brand.GREY))
        return badges

    def render(self) -> list[str]:
        """The whole visible page above the folds."""
        return [brand.banner(), "", " ".join(self._badges()), "", *self._board()]

    def _board(self) -> list[str]:
        tile = {State.PASSED: "sun-pass", State.FAILED: "sun-fail", State.RUNNING: "sun-run"}.get(self.state, "sun-unknown")
        title = f"<h3>{image(tile, 32, alt='CI-esta')} {self.headline()}</h3>"
        lead = "<br>".join(self.lead())
        plan = [*self.test_rows(), *self.lane_rows()]
        if self.state is State.RUNNING:
            table = f"<table>{''.join(plan)}</table>" if plan else "The plan is not ready yet: which tests and lanes run is still being decided."
            return [title, "", lead, "", table, ""]
        jobs = self.job_rows()
        clock = [table_row(self._clock())] if self.length and jobs else []
        body = "".join([*clock, *jobs, *plan])
        return [title, "", lead, "", *([f"<table>{body}</table>", "", self._legend(body), ""] if body else [])]


def alongside(jobs: Iterable[ObservedJobV1], others: list[ObservedJobV1]) -> bool:
    """Whether each of these jobs ran at the same time as one of the others."""
    return all(any((job.start_offset_seconds or 0) < (other.end_offset_seconds or 0) and (other.start_offset_seconds or 0) < (job.end_offset_seconds or 0)
                   for other in others) for job in jobs)


def failed_step(job: ObservedJobV1) -> str | None:
    return next((step.name for step in job.steps if step.conclusion in FAILED), None)
