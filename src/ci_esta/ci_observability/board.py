"""
The sticky's visible page: one board, from the moment CI starts until it has finished.

While CI runs the page holds only facts that stay true until the next edit: how long CI usually
takes, which tests and lanes were planned, and why. It never shows time passed or time left. When CI has
finished, the same page shows the verdict, one clock for the whole run, the jobs that set its
length, and what each lane did.

Every picture is a small static SVG from `docs/assets/board`, stretched by its HTML width: GitHub
strips styles from comments but keeps `width`. No run data goes into an image or its address, and
every row says in words what its picture shows.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from functools import cached_property
from statistics import median

from pydantic import ValidationError

from ci_esta.ci_observability import brand
from ci_esta.ci_observability.board_inputs import Prediction, prediction
from ci_esta.ci_observability.efficiency import reused_lanes, staggered
from ci_esta.ci_observability.lane_decisions import LANES_EXTENSION, LaneDecision, LaneRecord
from ci_esta.ci_observability.markdown import literal
from ci_esta.ci_observability.models import (
    CiObservabilityReportV1,
    CollectionStatus,
    ObservedGateV1,
    ObservedJobV1,
    TimingStatus,
)
from ci_esta.measurements import ReuseMeasurement, ShardPoolMeasurement
from ci_esta.timing import format_duration

FAILED = frozenset({"failure", "timed_out", "startup_failure", "action_required"})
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
    "expired_candidates": "its last pass is too old to reuse",
    "revoked_by_older_rerun": "a rerun withdrew its earlier pass",
    "contradicted_pr_evidence": "it failed in a recent run of this pull request",
    "contradicted_default_branch": "it failed in a recent run of the default branch",
    "rate_limited": "GitHub's rate limit stopped the search for an earlier pass",
    "api_limit_exceeded": "the search for an earlier pass reached its request limit",
    "job_inspection_limit": "the search for an earlier pass reached its job limit",
    "reuse_disabled": "reuse is switched off for this run",
}


class State(StrEnum):
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"
    #: Stopped, usually by a newer push, before anything failed.
    CANCELLED = "cancelled"
    #: CI ended, and nothing proves a required check passed or failed.
    UNPROVEN = "unproven"


MASCOTS = {State.RUNNING: "sun-run", State.UNPROVEN: "sun-run", State.CANCELLED: "sun-run", State.PASSED: "sun-pass", State.FAILED: "sun-fail"}
CLOCKS = {State.UNPROVEN: "clock-unknown", State.CANCELLED: "clock-unknown", State.PASSED: "clock-pass", State.FAILED: "clock-fail"}


def duration(seconds: float) -> str:
    return format_duration(seconds, rounded=True).removesuffix(" 0s")


def minutes(low: float, high: float) -> str:
    """The usual range in half minutes: "1 to 4 minutes", or one figure when both ends agree."""
    def words(seconds: float) -> str:
        halves = round(seconds / 30)
        return "half a minute" if halves == 1 else f"{halves // 2}{'½' if halves % 2 else ''}"

    first, last = words(low), words(high)
    unit = "" if last == "half a minute" else " minute" if last == "1" else " minutes"
    if first == last:
        return f"about {last}{unit}"
    if low < 30:
        return f"up to {last}{unit}"
    return f"{first} to {last}{unit}"


def count(number: int, noun: str) -> str:
    return f"{number:,} {noun}{'' if number == 1 else 's'}"


def short(name: str) -> str:
    """A reusable workflow's job repeats its caller's name, and a skipped matrix keeps its template: say neither."""
    caller, _, job = name.partition(" / ")
    said = re.sub(r"\$\{\{.*?\}\}", "…", job if job.startswith(caller) else name)
    return said if len(said) <= 120 else said[:119] + "…"


def image(name: str, width: int | str, height: int | None = None, alt: str = "") -> str:
    size = f' height="{height}"' if height is not None else ""
    return f'<img src="{brand.ASSETS_URL}/board/{name}.svg" width="{width}"{size} align="absmiddle" alt="{literal(alt)}">'


def icon(kind: str) -> str:
    says = {"ran": "passed", "skipped": "not run", "next": "will run", "undecided": "not decided yet"}
    return image(f"i-{kind}", 16, alt=says.get(kind, kind))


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

    @property
    def outcome(self) -> str:
        if self.job is None:
            return "undecided" if self.decision.decision == "execute" else "rested"
        if self.job.conclusion == "skipped" or self.decision.decision == "reused" and self.job.wall_seconds is None:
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
    def __init__(self, report: CiObservabilityReportV1, *, planned: bool = False) -> None:
        self.report = report
        #: Written before CI could have finished: this is the start or the plan page whatever has ended.
        self.planned = planned
        self.prediction: Prediction = prediction(report.extensions)
        self.record: LaneRecord | None = self._lane_record()
        #: When the last required check ended; None until all of them have.
        ends = [self.gate_seconds(gate) for gate in report.required_gates if gate.conclusion is not None]
        self.gates_end = max((end for end in ends if end is not None), default=None) if len(ends) == len(report.required_gates) else None
        jobs = report.latest_attempt_jobs
        self.ran = [job for job in jobs if job.wall_seconds is not None and job.timing_status is TimingStatus.COMPLETE]
        self.skipped = [job for job in jobs if job.conclusion == "skipped"]

    def _lane_record(self) -> LaneRecord | None:
        value = self.report.extensions.get(LANES_EXTENSION)
        try:
            return None if value is None else LaneRecord.model_validate(value)
        except ValidationError:
            return None  # An unreadable optional record must never cost the reader the report.

    def gate_seconds(self, gate: ObservedGateV1) -> float | None:
        """When a required check finished, on this attempt's clock."""
        rerun = self.report.provenance.run_attempt > 1
        return gate.elapsed_from_run_start_seconds if rerun else gate.elapsed_from_creation_seconds

    @cached_property
    def state(self) -> State:
        gates, jobs = self.report.required_gates, self.report.latest_attempt_jobs
        broken = {gate.conclusion for gate in gates} - {None, "success"}
        if broken - {"cancelled"}:
            return State.FAILED
        if self.planned:
            return State.RUNNING
        pending = self.report.work_pending
        # One cancelled job proves nothing while others run: a matrix stops its own shards.
        stopped = not pending and gates and self.gates_end is None and any(job.conclusion == "cancelled" for job in jobs)
        if broken or stopped or self.report.extensions.get("ci-esta.run-conclusion") == "cancelled":
            return State.FAILED if self.first_failure else State.CANCELLED
        if pending:
            return State.RUNNING
        if any(gate.matched and gate.conclusion is None for gate in gates):
            return State.RUNNING
        return State.PASSED if self.gates_end is not None else State.UNPROVEN

    @cached_property
    def seconds(self) -> float | None:
        """The run's length: to its last failed required check, its last required check, or its last job."""
        if self.state is State.FAILED:
            bad = [self.gate_seconds(gate) for gate in self.report.required_gates if gate.conclusion not in (None, "success")]
            return max((end for end in bad if end is not None), default=None)
        return self.gates_end or max((job.end_offset_seconds or 0 for job in self.ran), default=None)

    @cached_property
    def path(self) -> list[str]:
        analysis = self.report.critical_path
        return analysis.observed_path if analysis is not None and analysis.status == "complete" else []

    @cached_property
    def scale(self) -> float:
        ends = [job.end_offset_seconds or 0 for job in self.ran]
        return max(self.seconds or 0, self.prediction.high_seconds or 0 if self.state is State.PASSED else 0, *ends, 1) * 1.02

    @cached_property
    def pools(self) -> list[ShardPoolMeasurement]:
        return [item for item in self.report.measurements if isinstance(item, ShardPoolMeasurement)]

    # ---- lanes

    @cached_property
    def lanes(self) -> list[LaneRow]:
        """Every recorded decision; without a record, only the reuse this report has proof of."""
        proven = {lane.lane: lane for lane in reused_lanes(self.report)}
        decisions = self.record.lanes if self.record is not None else [
            LaneDecision.model_validate({"key": lane.lane, "job_name": lane.job, "decision": "reused", "reason_code": None, "source": {
                "run_id": lane.source_run_id, "run_attempt": lane.source_attempt, "duration_seconds": lane.source_seconds, "completed_at": None,
                "job_url": f"https://github.com/{self.report.provenance.repository}/actions/runs/{lane.source_run_id}"
                           f"/job/{lane.source_job_id}"}}) for lane in proven.values()]
        return [LaneRow(decision, self._lane_job(decision.job_name)) for decision in decisions]

    def _lane_job(self, name: str) -> ObservedJobV1 | None:
        jobs = self.report.latest_attempt_jobs
        # A skipped reusable workflow never expands: GitHub lists its caller only.
        for matches in ([job for job in jobs if job.name == name],
                        [job for job in jobs if job.conclusion == "skipped" and name.startswith(f"{job.name} / ")]):
            if matches:
                return matches[0] if len(matches) == 1 else None
        return None

    def lane_rows(self) -> list[str]:
        lanes = self.lanes
        if not lanes:
            asked = any(isinstance(item, ReuseMeasurement) for item in self.report.measurements)
            if self.record is None and (self.state is State.RUNNING or not asked):
                return []
            says = "no lane was checked for an earlier pass." if self.record is not None else (
                "none rested. This run did not record why.")
            return [table_row(f"<b>Lanes:</b> {says} {LANE}")]
        running = self.state is State.RUNNING
        rested = sum(lane.outcome == "rested" for lane in lanes)
        known = f"{rested or 'none'} of {len(lanes)} can rest" if running else f"{rested} of {len(lanes)} rested"
        if self.record is None:
            known = f"{rested} rested"
        order = ("rested", "ran", "undecided", "skipped")
        shown = sorted(lanes, key=lambda lane: order.index(lane.outcome))[:NAMED_LANES]
        rest = [short(lane.decision.job_name) for lane in lanes if lane not in shown]
        unnamed = f" and {len(rest) - LISTED_NAMES:,} more" if len(rest) > LISTED_NAMES else ""
        more = f" Also: {', '.join(literal(name) for name in rest[:LISTED_NAMES])}{unnamed}." if rest else ""
        return [table_row(f"<b>Lanes: {known}.</b> {LANE}{more}"),
                *(self._planned_lane(lane) if running else self._finished_lane(lane) for lane in shown)]

    def _planned_lane(self, lane: LaneRow) -> str:
        kind, words = {
            "rested": ("rested", f"rests: {lane.proof}"),
            "ran": ("next", f"will run: {lane.why}"),
            "skipped": ("skipped", f"not run. It could not rest either: {lane.why}"),
            "undecided": ("undecided", f"cannot rest: {lane.why}"),
        }[lane.outcome]
        return table_row(f"{icon(kind)} <b>{literal(short(lane.decision.job_name))}</b> · {words}")

    def _finished_lane(self, lane: LaneRow) -> str:
        name, job = f"<b>{literal(short(lane.decision.job_name))}</b>", lane.job
        if lane.outcome == "undecided":
            return table_row(f"{icon('undecided')} {name} · could not be matched to one job, so whether it ran is unknown")
        if lane.outcome == "ran" and job not in self.ran:
            # No time: a cancelled job may never have started, and an open one's time so far would go stale.
            ended = "was cancelled before it started" if job is not None and job.status == "completed" else "had not finished"
            return table_row(f"{icon('skipped')} {name} · {ended}")
        if lane.outcome == "ran" and job is not None:
            because = f"ran: {lane.why}" if lane.decision.decision == "execute" else "ran, although a pass could be reused"
            return table_row(f"{self.job_icon(job)} {name} · {self._took(job)}, {because}", self._track(job))
        if lane.outcome == "rested":
            return table_row(f"{icon('rested')} {name} · <b>rested</b>: {lane.proof}")
        # GitHub records that a job was skipped, never which condition did it.
        return table_row(f"{icon('skipped')} {name} · <b>not run</b>. It could not rest either: {lane.why}")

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
                         + (f", shard{'s' if len(failed) > 1 else ''} {', '.join(failed[:LISTED_NAMES])}{' and more' if len(failed) > LISTED_NAMES else ''} failed" if failed else ""))
        rows = [table_row(", ".join(facts) + ".")] if facts else []
        if left_out := self.unselected_test_lanes:
            unnamed = f" and {len(left_out) - LISTED_NAMES:,} more" if len(left_out) > LISTED_NAMES else ""
            rows.append(table_row(f"<b>Not selected for this change:</b> {', '.join(literal(name) for name in left_out[:LISTED_NAMES])}{unnamed}."))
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
        section = self.report.lane_selection
        if section is None or isinstance(section, dict):
            return []
        return sorted(name for name, selected in section.plan.lanes.items() if not selected)

    def _work_rows(self) -> list[str]:
        """A native selector's decisions, such as Bun's: it names its work and says why itself."""
        plan = self.report.work_selection
        if plan is None:
            return []
        rows = []
        for item in plan.decisions[:NAMED_LANES]:
            execution = item.execution
            ran = (f", {len(execution.executed_files):,} of {execution.total_files:,} files ran"
                   if execution is not None and execution.executed_files is not None else "")
            kind, says = {"reused": ("rested", "<b>rested</b> on a matching receipt"),
                          "unaffected": ("skipped", "<b>not needed</b>"),
                          "run": ("next", "<b>selected</b>")}[item.decision]
            if execution is not None and execution.status in ("passed", "failed"):
                kind = {"passed": "ran", "failed": "failed"}[execution.status] if item.decision == "run" else kind
            rows.append(table_row(f"{icon(kind)} <b>{literal(item.name)}</b> · {says}{ran}: {literal(item.reason[:300])}"))
        rest = len(plan.decisions) - len(rows)
        return rows + ([table_row(f"{count(rest, 'more decision')} in the Test plan below.")] if rest else [])

    # ---- jobs

    def _kind(self, job: ObservedJobV1) -> str:
        return "failed" if job.conclusion in FAILED else "ran" if job.conclusion == "success" else "skipped"

    def job_icon(self, job: ObservedJobV1) -> str:
        return icon(self._kind(job))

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
    def first_failure(self) -> ObservedJobV1 | None:
        failed = [job for job in self.report.latest_attempt_jobs if job.conclusion in FAILED]
        return min(failed, key=lambda job: (job.end_offset_seconds is None, job.end_offset_seconds, job.name), default=None)

    def link(self, job: ObservedJobV1) -> str:
        source = self.report.provenance
        return (f'<a href="https://github.com/{source.repository}/actions/runs/{job.source_run_id or source.run_id}'
                f'/job/{job.job_id}">{literal(short(job.name))}</a>')

    def job_rows(self) -> list[str]:
        lane_jobs = {lane.job.job_id for lane in self.lanes if lane.job is not None}
        others = [job for job in self.ran if job.job_id not in lane_jobs or job.conclusion in FAILED]
        # Without a dependency graph no job is known to have set the finish time: show the longest.
        key = [job for job in others if job.name in self.path or job.conclusion in FAILED]
        ranked = sorted(key or others, key=lambda job: (
            job is not self.first_failure, job.name not in self.path, -(job.wall_seconds or 0), job.name))
        shown = sorted(ranked[:DRAWN_JOBS], key=lambda job: (job.start_offset_seconds or 0, job.name))
        if not shown:
            return []
        rest = [job for job in others if job not in shown]
        broken = sum(job.conclusion in FAILED for job in rest)
        spent = f"How the {duration(self.seconds)} were spent." if self.state is State.FAILED and self.seconds else "What set the finish time."
        title = spent if self.path else "Failed jobs." if key else "Longest jobs."
        # A lane on the path has its own row further down, so the rows here are then not the whole chain.
        below = [job for job in self.ran if job.job_id in lane_jobs and job.name in self.path and job not in shown]
        chain = ""
        if below:
            names = " and ".join(literal(short(job.name)) for job in below)
            chain = f" The lane{'s' if len(below) > 1 else ''} {names}, below, {'were' if len(below) > 1 else 'was'} part of it."
        elif self.path and {job.job_id for job in shown} == {job.job_id for job in self.ran if job.name in self.path}:
            chain = " Each job waited for the one above."
        more = f" {count(len(rest), 'other job')} ran alongside{f', {broken} of them failed' if broken else ''}." if rest else ""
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
        first, seconds = self.first_failure, self.seconds
        if self.state is State.RUNNING:
            if self.late:
                return "CI is taking longer than usual"
            return f"CI is running. It usually takes {self.usual}." if self.usual else "CI is running"
        if self.state is State.PASSED:
            return f"Passed in {duration(seconds)}" if seconds is not None else "Passed"
        if self.state is State.FAILED:
            if first is not None and first.end_offset_seconds is not None:
                verb = "timed out" if first.conclusion == "timed_out" else "failed"
                return f"First job {verb} at {duration(first.end_offset_seconds)}"
            ended = self._gate_ending()
            return f"Required check {ended}" + (f" after {duration(seconds)}" if seconds is not None else "")
        if self.state is State.CANCELLED:
            return "CI was cancelled"
        if self.report.collection_status is CollectionStatus.UNAVAILABLE:
            return "No timing for this run"
        return "CI finished, but no required check proves a pass"

    @property
    def usual(self) -> str:
        low, high = self.prediction.low_seconds, self.prediction.high_seconds
        return minutes(low, high) if low is not None and high is not None else ""

    @property
    def late(self) -> bool:
        source, total = self.report.provenance, self.prediction.high_seconds
        start = source.workflow_run_started_at if source.run_attempt > 1 else source.workflow_created_at
        return bool(start and total and (source.observed_at - start).total_seconds() > total)

    def _gate_ending(self) -> str:
        endings = {gate.conclusion for gate in self.report.required_gates if gate.conclusion not in (None, "success")}
        only = endings.pop() if len(endings) == 1 else "failure"
        return {"failure": "failed", "error": "failed", "timed_out": "timed out", "cancelled": "was cancelled",
                "skipped": "was skipped"}.get(only or "", "did not pass")

    def lead(self) -> list[str]:
        """The lines under the headline: what it rests on, then at most one thing worth knowing."""
        if self.state is State.FAILED:
            lines = [self._failure()]
        elif self.state is State.CANCELLED:
            lines = ["No job had failed by then. A newer push usually cancels the run before it."]
        elif self.state is State.UNPROVEN:
            missing = [gate.display_name for gate in self.report.required_gates if not gate.matched]
            lines = [f"Required check not found: {', '.join(literal(name) for name in missing)}."] if missing else (
                ["CI-esta was not told which check is required, so it cannot say this run passed."]
                if self.report.collection_status is not CollectionStatus.UNAVAILABLE else
                [literal(error) for error in self.report.collection_errors])
        elif self.usual:
            runs = f"of the last {self.prediction.sample} passing PR runs"
            lines = [f"<b>{self._pace()}</b> 8 in 10 {runs} took {self.usual}." if self.state is State.PASSED else
                     f"Longer than 9 in 10 {runs}." if self.late else f"8 in 10 {runs}."]
        elif self.state is State.PASSED and not self.prediction.reason:
            lines = []  # A finished run without a recorded prediction, such as one from an older report.
        else:
            lines = [f"No prediction yet{f': {literal(self.prediction.reason)}' if self.prediction.reason else ''}."]
        if self.state is State.PASSED and (first := self.first_failure):
            others = sum(job.conclusion in FAILED for job in self.report.latest_attempt_jobs) - 1
            lines.insert(0, f"⚠️ {self.link(first)} failed, but it is not a required check." if not others else
                         f"⚠️ {self.link(first)} and {count(others, 'other job')} failed, but none is a required check.")
        noticed = self._noticed() if self.state in (State.PASSED, State.FAILED) else None
        return [line for line in [*lines, noticed] if line]

    def _pace(self) -> str:
        """How this run compares with the usual range. Only a passed run is compared."""
        assert self.seconds is not None and self.prediction.low_seconds is not None and self.prediction.high_seconds is not None
        return ("Slower than usual." if self.seconds > self.prediction.high_seconds else
                "Faster than usual." if self.seconds < self.prediction.low_seconds else "The usual time.")

    def _failure(self) -> str:
        first, seconds = self.first_failure, self.seconds
        bad = [gate for gate in self.report.required_gates if gate.conclusion not in (None, "success")]
        names = ", ".join(literal(gate.display_name) for gate in bad)
        if first is None:
            return f"{names}. No failed job was recorded." if names else ""
        step = failed_step(first)
        line = self.link(first) + (f", at step <code>{literal(step)}</code>." if step else ".")
        if seconds is None or first.end_offset_seconds is None or any(gate.observed_job_id == first.job_id for gate in bad):
            return line
        which = "Required check" if len(bad) == 1 else f"The last of {len(bad)} required checks"
        return f"{line} {which} {self._gate_ending()} {duration(max(0, seconds - first.end_offset_seconds))} later."

    def _noticed(self) -> str | None:
        """A measured fact worth a look. It states time spent and never promises a saving."""
        total = self.seconds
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
        if queued >= QUEUE_SHARE * total:
            facts.append(f"<b>{duration(queued)}</b> of the {duration(total)} was spent in the runner queue (the dots)")
        for pool in self.pools if self.state is State.PASSED else []:
            times = [shard.seconds for shard in pool.shards]
            headroom = pool.wall_seconds - sum(times) / len(times)
            whole = len(times) == pool.configured_shards and not staggered(pool)
            if whole and min(times) > 0 and max(times) >= TAIL_RATIO * median(times) and headroom >= HEADROOM_SHARE * total:
                facts.append(f"one of {len(times)} test shards ran {max(times) / median(times):.1f}× as long as the typical one "
                             f"({duration(headroom)} of shard headroom)")
                break
        return "💡 <b>Worth knowing:</b> " + ", and ".join(facts) + "." if facts else None

    # ---- the page

    def _clock(self) -> str:
        assert self.seconds is not None, "the clock needs a finished run"
        top = strip([(CLOCKS[self.state], 0, self.seconds)], self.scale, 26, empty="clear")
        middle, (low, high) = "", (self.prediction.low_seconds, self.prediction.high_seconds)
        if self.state is State.PASSED and low is not None and high is not None:
            label = "usual-label" if _share(low, self.scale) > 15 else "clear"
            middle = "<br>" + strip([("usual", low, high)], self.scale, 12, empty=label, rest="clear")
        return f"{top}{middle}<br>{_ruler(self.scale)}"

    def _legend(self, body: str) -> str:
        says = (("finish", "set the finish time"), ("ran", "ran alongside" if self.path else "ran"),
                ("failed", "failed"), ("wait", "waited for a runner"))
        used = [f"{image(name, 22)} {words}" for name, words in says if f"/{name}.svg" in body]
        return f"<sub>{' &nbsp; '.join(used)}</sub>" if used else ""

    def render(self) -> list[str]:
        """The whole visible page above the folds."""
        title = f"<h3>{image(MASCOTS[self.state], 40, alt='CI-esta')} {self.headline()}</h3>"
        lead = "<br>".join(self.lead())
        plan = [*self.test_rows(), *self.lane_rows()]
        if self.state is State.RUNNING:
            table = f"<table>{''.join(plan)}</table>" if plan else "The plan is not ready yet: which tests and lanes run is still being decided."
            return [title, "", lead, "", table, ""]
        jobs = self.job_rows()
        clock = [table_row(self._clock())] if self.seconds and jobs else []
        body = "".join([*clock, *jobs, *plan])
        return [title, "", lead, "", *([f"<table>{body}</table>", "", self._legend(body), ""] if body else [])]


def failed_step(job: ObservedJobV1) -> str | None:
    return next((step.name for step in job.steps if step.conclusion in FAILED), None)
