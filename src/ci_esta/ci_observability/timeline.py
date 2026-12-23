"""
Render the sticky's CI timeline as a Mermaid gantt chart.

Each job is one row, named in the left column; its bar is its run, labeled with how long it took
and how long it first waited for a runner. Orange marks the chain the merge waited on, and a
green bar runs on from CI gates passed. GitHub's Mermaid ignores `displayMode: compact`, so a wait
cannot share its job's row as a bar of its own, and it ignores `rightPadding`, so the CI gates passed
bar is what keeps the last jobs clear of the zoom and pan buttons GitHub draws on the right edge.

The chain comes from the critical-path analysis of the workflow's `needs` graph when it is
complete. Without it, the chain is inferred from timestamps: GitHub creates a job when the jobs
it needs complete, so a job's predecessor is the one that finished just before it was created.
The footnote says which source drew the chain. Bars are observed API timestamps.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta

from ci_esta.ci_observability import markdown
from ci_esta.ci_observability._bars import format_nb_seconds, job_url, percent_bar, short_job_name
from ci_esta.ci_observability.bottlenecks import critical_path_delay_breakdown
from ci_esta.ci_observability.enrichment.primitives import format_seconds
from ci_esta.ci_observability.job_names import job_family
from ci_esta.ci_observability.models import CiObservabilityReportV1, ObservedJobV1, TimingStatus

#: A predecessor finished at most this long before its successor was created...
CHAIN_GAP_SECONDS = 15.0
#: ...or this long after: GitHub's timestamps have second precision and are not ordered exactly.
CHAIN_SLACK_SECONDS = 3.0
#: Waits shorter than this are not shown: they are noise at the chart's scale.
SHOWN_QUEUE_SECONDS = 5.0
#: The CI gates passed bar extends the axis by this share of the run, so GitHub's zoom and pan
#: buttons, drawn over the chart's right edge, cover it instead of the last jobs.
CONTROLS_SHARE = 0.3
#: Row labels are cut to this many characters; the left column is fixed width.
LABEL_CHARACTERS = 32
#: Bars are dates on a fixed origin, not bare seconds: GitHub's Mermaid does not parse `dateFormat X`
#: start times, and drew every bar from the axis origin.
ORIGIN = datetime(2000, 1, 1)
DATE_FORMAT = "YYYY-MM-DD HH:mm:ss"

#: GitHub renders the chart on its own light or dark background, so every color has to read on
#: both: saturated bars with white text, and mid-grey text outside them.
THEME = {
    "theme": "base",
    "themeVariables": {
        "fontFamily": "-apple-system, BlinkMacSystemFont, Segoe UI, Helvetica, Arial, sans-serif",
        "fontSize": "13px",
        "doneTaskBkgColor": "#3B82F6",
        "doneTaskBorderColor": "#2563EB",
        "critBkgColor": "#EA580C",
        "activeTaskBkgColor": "#2EA043",
        "activeTaskBorderColor": "#1A7F37",
        "critBorderColor": "#C2410C",
        "taskBkgColor": "#3B82F6",
        "taskBorderColor": "#2563EB",
        "taskTextColor": "#FFFFFF",
        "taskTextDarkColor": "#FFFFFF",
        "taskTextLightColor": "#FFFFFF",
        "taskTextOutsideColor": "#8B949E",
        "titleColor": "#8B949E",
        "sectionBkgColor": "rgba(234, 88, 12, 0.07)",
        "altSectionBkgColor": "rgba(139, 148, 158, 0.05)",
        "sectionBkgColor2": "rgba(234, 88, 12, 0.07)",
        "gridColor": "rgba(139, 148, 158, 0.3)",
        "todayLineColor": "rgba(0, 0, 0, 0)",
    },
    "gantt": {
        "barHeight": 20,
        "barGap": 6,
        "topPadding": 44,
        "leftPadding": 230,
        "sectionFontSize": 13,
        "fontSize": 12,
    },
}


def _label(value: str) -> str:
    """
    Mermaid ends a task's label at a colon and treats `#` and `;` as syntax.

    A long name is cut in the middle: its start says what it is, and its end tells shards and
    matrix legs apart.
    """
    for character in (":", "#", ";"):
        value = value.replace(character, " ")
    value = " ".join(value.split())
    if len(value) <= LABEL_CHARACTERS:
        return value
    head = LABEL_CHARACTERS // 2
    return value[:head] + "…" + value[-(LABEL_CHARACTERS - head - 1) :]


def _timed(report: CiObservabilityReportV1) -> list[ObservedJobV1]:
    return [
        job
        for job in report.latest_attempt_jobs
        if job.start_offset_seconds is not None
        and job.end_offset_seconds is not None
        and job.end_offset_seconds > job.start_offset_seconds
    ]


def _ready_at(job: ObservedJobV1) -> float:
    """When the job became runnable: created, or started when GitHub gave no creation time."""
    if job.queued_offset_seconds is not None:
        return job.queued_offset_seconds
    assert job.start_offset_seconds is not None, "timed jobs have a start"
    return job.start_offset_seconds


def critical_chain(jobs: list[ObservedJobV1], merge_ready_seconds: float | None) -> list[ObservedJobV1]:
    """
    The jobs the merge waited on, first to last, inferred from timestamps.

    The chain ends at the last job to finish by CI gates passed (or at all), and walks back through
    the job that finished just before each one was created.
    """
    ends = [job for job in jobs if job.end_offset_seconds is not None]
    if merge_ready_seconds is not None:
        ends = [job for job in ends if (job.end_offset_seconds or 0) <= merge_ready_seconds + CHAIN_SLACK_SECONDS]
    if not ends:
        return []
    current = max(ends, key=lambda job: (job.end_offset_seconds or 0, job.name))
    chain = [current]
    while True:
        ready = _ready_at(current)
        predecessors = [
            job
            for job in jobs
            if job not in chain
            and job.end_offset_seconds is not None
            and ready - CHAIN_GAP_SECONDS <= job.end_offset_seconds <= ready + CHAIN_SLACK_SECONDS
        ]
        if not predecessors:
            return list(reversed(chain))
        current = max(predecessors, key=lambda job: (job.end_offset_seconds or 0, job.name))
        chain.append(current)


def _row_label(job: ObservedJobV1) -> str:
    """The job's name for the left column; a matrix leg reads `tests · 3.14, ubuntu-latest`."""
    # A reusable workflow's jobs share its caller's prefix (`Contracts / Suite · 1`); keep the job's own name.
    name = job.name.rsplit(" / ", 1)[-1]
    family = job_family(name)
    if name != family and name.endswith(")"):
        name = f"{family} · {name[len(family) + 2 : -1]}"
    return _label(name + (" (running)" if job.timing_status == TimingStatus.ACCRUED else ""))


def _at(offset: int) -> str:
    """An offset from workflow creation as a date on a fixed origin, so the axis reads minutes:seconds."""
    return (ORIGIN + timedelta(seconds=offset)).strftime("%Y-%m-%d %H:%M:%S")


def _bar_label(job: ObservedJobV1) -> str:
    """How long the job ran, and how long it first waited for a runner when that was noticeable."""
    label = format_seconds(job.wall_seconds) if job.wall_seconds is not None else "running"
    queued, start = job.queued_offset_seconds, job.start_offset_seconds
    if queued is not None and start is not None and start - queued >= SHOWN_QUEUE_SECONDS:
        label += f" · ⏳ {format_seconds(start - queued)}"
    return label


def _chain(report: CiObservabilityReportV1, jobs: list[ObservedJobV1]) -> tuple[set[int], bool]:
    """
    The jobs to mark orange, and whether they come from the workflow's dependency graph.

    The critical-path analysis reads the workflow's `needs` and is authoritative when it is
    complete; timestamps stand in only when the graph is unavailable.
    """
    path = report.critical_path
    if path is not None and path.status == "complete":
        names = set(path.observed_path)
        return {job.job_id for job in jobs if job.name in names}, True
    return {job.job_id for job in critical_chain(jobs, report.attempt_elapsed_seconds)}, False


def render_timeline(report: CiObservabilityReportV1) -> list[str]:
    jobs = _timed(report)
    merge_ready = report.attempt_elapsed_seconds
    if not jobs and merge_ready is None:
        return []
    chain, from_graph = _chain(report, jobs)
    title = (
        f"{format_seconds(merge_ready)} to CI gates passed · orange is what the CI gates waited on"
        if merge_ready is not None
        else "CI jobs from workflow creation · orange is the longest chain"
    )
    latest = max([*(job.end_offset_seconds or 0 for job in jobs), merge_ready or 0])
    lines = [
        "```mermaid",
        f"%%{{init: {json.dumps(THEME)}}}%%",
        "gantt",
        f"    title {title}",
        f"    dateFormat {DATE_FORMAT}",
        f"    axisFormat {'%H:%M:%S' if latest >= 3600 else '%M:%S'}",
        "    todayMarker off",
    ]
    # Each job is its own section, so it gets one row beside its name.
    for index, job in enumerate(sorted(jobs, key=lambda item: (_ready_at(item), item.start_offset_seconds, item.name))):
        start, end = int(job.start_offset_seconds or 0), int(job.end_offset_seconds or 0)
        lines.append(f"    section {_row_label(job)}")
        tag = "crit" if job.job_id in chain else "done"
        lines.append(f"    {_bar_label(job)} :{tag}, j{index}, {_at(start)}, {_at(max(end, start + 1))}")
    if merge_ready is not None:
        ready = math.ceil(merge_ready)
        lines += [
            f"    section ✅ CI gates passed {format_seconds(merge_ready)}",
            f"    ✅ :active, m, {_at(ready)}, {_at(ready + max(math.ceil(ready * CONTROLS_SHARE), 1))}",
        ]
    source = (
        "the critical path through the workflow's `needs` graph"
        if from_graph
        else "the chain of jobs that set the finish time, inferred from when each job was created and its "
        "predecessor finished"
    )
    footnote = (
        f"⏳: job creation-to-start delay, including scheduling/admission. Orange: {source}. "
        "Bars are observed API timestamps."
    )
    return [*lines, "```", "", f"<sub>{footnote}</sub>", ""]


#: Maximum rows rendered in the Checks waterfall before omitting non-critical parallel jobs.
WATERFALL_MAX_JOBS = 40


def render_waterfall(
    report: CiObservabilityReportV1,
    *,
    assets_base_url: str | None = None,
    exclude_job_ids: set[int] | None = None,
    max_jobs: int = WATERFALL_MAX_JOBS,
) -> list[str]:
    """Render an inline SVG job waterfall for the Checks fold.

    Every row identifies failure, critical path, gate role, and runner wait in text without
    relying on color alone, and keeps large matrices within GitHub's comment size cap.
    """
    excluded = exclude_job_ids or set()
    jobs = [job for job in _timed(report) if job.job_id not in excluded]
    if not jobs:
        return []

    chain_ids, from_graph = _chain(report, jobs)
    gate_ids = {gate.observed_job_id for gate in report.required_gates if gate.observed_job_id is not None}
    total_span = max([*(job.end_offset_seconds or 0.0 for job in jobs), report.attempt_elapsed_seconds or 0.0, 1.0])

    omitted = 0
    if len(jobs) > max_jobs:
        priority = [
            job
            for job in jobs
            if job.job_id in chain_ids
            or job.job_id in gate_ids
            or job.conclusion in {"failure", "timed_out", "cancelled"}
        ]
        priority_ids = {job.job_id for job in priority}
        rest = sorted(
            (job for job in jobs if job.job_id not in priority_ids),
            key=lambda item: (item.wall_seconds or 0.0, item.name),
            reverse=True,
        )
        keep_budget = max(0, max_jobs - len(priority))
        selected = [*priority, *rest[:keep_budget]]
        omitted = len(jobs) - len(selected)
        jobs = selected

    ordered = sorted(jobs, key=lambda item: (_ready_at(item), item.start_offset_seconds or 0.0, item.name))
    lines = [
        f"| Job | Timeline (0s → {format_seconds(total_span)}) | Run / wait |",
        "| :--- | :--- | ---: |",
    ]
    for job in ordered:
        q_start = _ready_at(job)
        s_off = job.start_offset_seconds or 0.0
        e_off = job.end_offset_seconds or s_off
        q_dur = max(0.0, s_off - q_start)
        r_dur = max(0.0, e_off - s_off)
        pre = max(0.0, q_start)
        post = max(0.0, total_span - e_off)

        is_cp = job.job_id in chain_ids
        is_gate = job.job_id in gate_ids
        role_tags: list[str] = []
        if job.conclusion in {"failure", "timed_out"}:
            bar_kind, symbol = "fail", "✕"
            role_tags.append("failed")
        elif job.conclusion == "cancelled":
            bar_kind, symbol = "warn", "⊘"
            role_tags.append("cancelled")
        elif job.timing_status == TimingStatus.ACCRUED or job.status == "in_progress":
            bar_kind, symbol = "warn", "◔"
            role_tags.append("running")
        elif is_gate and job.conclusion == "success":
            bar_kind, symbol = "pass", "✓"
        elif is_cp:
            bar_kind, symbol = "crit", "◆"
        else:
            bar_kind, symbol = "run", "·"
        if is_gate:
            role_tags.append("gate")
        if is_cp:
            role_tags.append("critical path")
        role = " · ".join(role_tags)

        parts: list[tuple[str, float]] = []
        if pre >= total_span * 0.015:
            parts.append(("track", pre))
        if q_dur >= total_span * 0.015:
            parts.append(("queue", q_dur))
        parts.append((bar_kind, max(r_dur, total_span * 0.02)))
        if post >= total_span * 0.015:
            parts.append(("track", post))

        wall = job.wall_seconds if job.wall_seconds is not None else r_dur
        alt_bits = [f"wait {format_seconds(q_dur)}" if q_dur >= 1 else "", f"run {format_seconds(wall)}"]
        if role:
            alt_bits.append(role)
        bar = percent_bar(
            parts,
            assets_base_url=assets_base_url,
            alt=", ".join(bit for bit in alt_bits if bit),
        )

        display_name = short_job_name(job.name)
        if len(display_name) > 42:
            display_name = display_name[:41].rstrip() + "…"
        url = job_url(report.provenance.repository, report.provenance.run_id, job.job_id)
        escaped = markdown.cell(display_name)
        linked = f"[**{escaped}**]({url})" if (is_cp or is_gate or bar_kind == "fail") else f"[{escaped}]({url})"
        role_note = f"<br><sub>{role}</sub>" if role else ""
        job_cell = f"{symbol} {linked}{role_note}"
        wait_note = f"<br><sub>{format_nb_seconds(q_dur)}&nbsp;wait</sub>" if q_dur >= 1 else ""
        time_cell = f"**{format_nb_seconds(wall)}**{wait_note}"
        lines.append(f"| {job_cell} | {bar} | {time_cell} |")

    lines.append("")
    if omitted:
        lines.append(f"<sub>+{omitted} additional parallel jobs omitted to keep the comment bounded.</sub>")
    breakdown = critical_path_delay_breakdown(report)
    if breakdown is not None:
        if breakdown.queue_seconds is not None and breakdown.handoff_seconds is not None:
            delay_detail = (
                f"{format_seconds(breakdown.queue_seconds)} in runner queue + "
                f"{format_seconds(breakdown.handoff_seconds)} handoff"
            )
        else:
            delay_detail = f"{format_seconds(breakdown.total_delay_seconds)} waiting/scheduling"
        path_text = " → ".join(markdown.html_code(short_job_name(name)) for name in breakdown.observed_path)
        lines.append(
            f"<sub><strong>Critical path ({format_seconds(breakdown.observed_elapsed_seconds)}):</strong> "
            f"{format_seconds(breakdown.execution_seconds)} execution, {delay_detail} · {path_text}.</sub>"
        )
    else:
        source = "workflow `needs` graph" if from_graph else "job timestamps"
        lines.append(
            f"<sub>Symbols: ✕ failed · ◆ critical path ({source}) · ✓ gate · · parallel. "
            "Amber bar prefix shows runner wait; waiting is measured exposure, not a promised saving.</sub>"
        )
    return lines


#: Maximum slow-step hotspot rows shown directly in the Checks fold.
SLOW_STEPS_MAX_ROWS = 12


def render_slow_steps(
    report: CiObservabilityReportV1,
    *,
    exclude_job_ids: set[int] | None = None,
    max_steps: int = SLOW_STEPS_MAX_ROWS,
    min_seconds: float = 1.0,
) -> list[str]:
    """Render top slow and failing steps across active jobs for the Checks fold."""
    excluded = exclude_job_ids or set()
    considered = [job for job in report.latest_attempt_jobs if job.job_id not in excluded]
    if not considered:
        return []
    active = [job for job in considered if job.conclusion != "skipped"]
    skipped_count = len(considered) - len(active)

    hotspots: list[tuple[bool, float, ObservedJobV1, str, float]] = []
    jobs_without_step_timing = 0
    for job in active:
        timed_steps = [step for step in job.steps if step.wall_seconds is not None]
        if not timed_steps:
            jobs_without_step_timing += 1
            continue
        for step in timed_steps:
            wall = step.wall_seconds
            assert wall is not None
            failed_step = step.conclusion in {"failure", "timed_out"}
            if failed_step or wall >= min_seconds:
                hotspots.append((failed_step, wall, job, step.name, wall))

    hotspots.sort(key=lambda item: (not item[0], -item[1], item[2].name, item[3]))
    shown = hotspots[:max_steps]
    omitted_steps = max(0, len(hotspots) - len(shown))

    lines: list[str] = []
    if shown:
        lines += [
            "| Step | Job | Duration | Share of job |",
            "| :--- | :--- | ---: | ---: |",
        ]
        for failed_step, _, job, step_name, step_wall in shown:
            url = job_url(report.provenance.repository, report.provenance.run_id, job.job_id)
            prefix = "✕ " if failed_step else ""
            step_cell = f"{prefix}{markdown.cell(markdown.code(step_name))}"
            job_cell = f"[{markdown.cell(short_job_name(job.name))}]({url})"
            share = (
                f"{min(100, round(step_wall / job.wall_seconds * 100))}%"
                if job.wall_seconds and job.wall_seconds > 0
                else "—"
            )
            lines.append(f"| {step_cell} | {job_cell} | **{format_nb_seconds(step_wall)}** | {share} |")

    notes: list[str] = []
    if omitted_steps:
        notes.append(f"+{omitted_steps} additional timed {'step' if omitted_steps == 1 else 'steps'} omitted.")
    if jobs_without_step_timing:
        notes.append(
            f"Step timing unavailable for {jobs_without_step_timing} active "
            f"{'job' if jobs_without_step_timing == 1 else 'jobs'}."
        )
    if skipped_count:
        notes.append(f"{skipped_count} skipped {'job' if skipped_count == 1 else 'jobs'} not run.")
    notes.append("Step times explain job time and are not added to runner usage; unavailable timestamps are never zero.")
    if lines:
        lines.append("")
    lines.append(f"<sub>{' '.join(notes)}</sub>")
    return lines
