"""
GitHub composite-action adapter for the shared CI observability reporter.
"""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING

from ci_esta.github_outputs import append_outputs

if TYPE_CHECKING:
    from pytest_selective.impact_models import SelectionExplanation

    from ci_esta.ci_observability.python_selection_models import LaneSelectionSectionV1, SelectionSectionV1

import httpx
from pydantic import BaseModel, ConfigDict, Field, JsonValue, TypeAdapter

from ci_esta.ci_observability.enrichment.profiles import pytest_timings
from ci_esta.ci_observability.github import GitHubActionsClient, linked_worker_runs
from ci_esta.ci_observability.impact import ImpactComparison, collect_impact
from ci_esta.ci_observability.lane_decisions import LANES_EXTENSION, read_lane_record
from ci_esta.ci_observability.models import (
    ActionsJobGateSelectorV1,
    CiObservabilityReportV1,
    CommitStatusGateSelectorV1,
    FullSuiteReferenceV1,
    GateSelectorV1,
    GitHubJobV1,
    GitHubRunJobsV1,
    GitHubRunV1,
    RepositorySignalV1,
    RunnerSkuRateV1,
    StickyPhase,
)
from ci_esta.ci_observability.pr_resolution import (
    PR_EVENTS,
    resolve_pull_request_number,
    sticky_error_detail,
)
from ci_esta.ci_observability.prediction import PREDICTION_EXTENSION, Prediction, fetch_prediction
from ci_esta.ci_observability.providers import EXTENSION, collect_evidence, evidence_jobs, parse_plugins
from ci_esta.ci_observability.report import (
    _runner_cost,
    build_report,
    build_unavailable_report,
    render_markdown,
    render_prometheus,
    sticky_marker,
    sticky_snapshot,
)
from ci_esta.ci_observability.work_selection import WorkSelectionV1
from ci_esta.ci_observability.workload import JobMarkers, parse_operation_markers, with_operation_markers

GATE_SELECTORS_ADAPTER = TypeAdapter(list[GateSelectorV1])
EXTENSIONS_ADAPTER = TypeAdapter(dict[str, JsonValue])
REPOSITORY_SIGNALS_ADAPTER = TypeAdapter(list[RepositorySignalV1])
RUNNER_SKU_RATES_ADAPTER = TypeAdapter(list[RunnerSkuRateV1])
#: Recent comparable full-suite runs the saving takes the median of, so one odd run cannot set it.
REFERENCE_SAMPLE = 5
# Optional savings estimates cannot scan or download the repository's full
# retained artifact history. Missing comparable samples remain unknown.
REFERENCE_CANDIDATE_LIMIT = 10
#: A reference counts only while its suite has about the size of this run's.
REFERENCE_SIZE_TOLERANCE = 0.1


class ActionConfig(BaseModel):
    model_config = ConfigDict(frozen=True)

    repository: str
    github_token: str
    workflow_source_token: str = Field(default="", repr=False)
    api_url: str
    run_id: int
    run_attempt: int
    commit_sha: str
    pull_request_number: int | None
    gate_selectors: list[GateSelectorV1]
    repository_signals: list[RepositorySignalV1]
    extensions: dict[str, JsonValue]
    report_output: Path
    markdown_output: Path
    prometheus_output: Path
    post_sticky: bool
    append_summary: bool
    pricing_plugins: tuple[str, ...] = ()
    runner_sku_rates: list[RunnerSkuRateV1] = Field(default_factory=list)
    #: Each artifact holds one JSON file. Empty disables the section or the reference.
    test_selection_artifact: str = ""
    full_suite_reference_artifact: str = ""
    full_suite_reference_output: Path = Path("ci-full-suite-reference.json")
    #: The run's pytest-selective lane plan; empty disables the lane section.
    lane_selection_artifact: str = ""
    sticky_phase: StickyPhase | None = None
    publisher_job: str = ""
    #: Keys the sticky, so several observed workflows each keep their own comment.
    sticky_key: str = ""
    sticky_workflow: str = ""
    work_selection_artifact: str = ""
    impact_comparisons: list[ImpactComparison] = Field(default_factory=list, max_length=12)
    job_dependencies: dict[str, list[str]] = Field(default_factory=dict)
    analyze_critical_path: bool = False

    @classmethod
    def from_environment(cls) -> "ActionConfig":
        pull_request = os.environ.get("INPUT_PULL_REQUEST_NUMBER", "").strip()
        extensions_file = os.environ.get("INPUT_EXTENSIONS_FILE", "").strip()
        repository_signals_file = os.environ.get("INPUT_REPOSITORY_SIGNALS_FILE", "").strip()
        extensions: dict[str, JsonValue] = {}
        repository_signals: list[RepositorySignalV1] = []
        if extensions_file:
            extensions = EXTENSIONS_ADAPTER.validate_json(Path(extensions_file).read_bytes())
        if repository_signals_file:
            repository_signals = REPOSITORY_SIGNALS_ADAPTER.validate_json(Path(repository_signals_file).read_bytes())
        return cls(
            repository=os.environ["GITHUB_REPOSITORY"],
            github_token=os.environ["INPUT_GITHUB_TOKEN"],
            workflow_source_token=os.environ.get("INPUT_WORKFLOW_SOURCE_TOKEN", ""),
            api_url=os.environ.get("GITHUB_API_URL", "https://api.github.com"),
            run_id=int(os.environ["INPUT_RUN_ID"]),
            run_attempt=int(os.environ["INPUT_RUN_ATTEMPT"]),
            commit_sha=os.environ["INPUT_COMMIT_SHA"],
            pull_request_number=(
                int(pull_request) if pull_request and pull_request.lower() != "null" else None
            ),
            gate_selectors=GATE_SELECTORS_ADAPTER.validate_json(os.environ.get("INPUT_REQUIRED_GATES_JSON", "[]")),
            repository_signals=repository_signals,
            extensions=extensions,
            report_output=Path(os.environ["INPUT_REPORT_OUTPUT"]),
            markdown_output=Path(os.environ["INPUT_MARKDOWN_OUTPUT"]),
            prometheus_output=Path(os.environ["INPUT_PROMETHEUS_OUTPUT"]),
            post_sticky=os.environ.get("INPUT_POST_STICKY", "true").lower() == "true",
            append_summary=os.environ.get("INPUT_APPEND_SUMMARY", "true").lower() == "true",
            pricing_plugins=parse_plugins(os.environ.get("INPUT_RUNNER_PRICING_PLUGINS", "")),
            runner_sku_rates=RUNNER_SKU_RATES_ADAPTER.validate_json(
                os.environ.get("INPUT_RUNNER_SKU_RATES_JSON", "[]")
            ),
            test_selection_artifact=os.environ.get("INPUT_TEST_SELECTION_ARTIFACT", "").strip(),
            full_suite_reference_artifact=os.environ.get("INPUT_FULL_SUITE_REFERENCE_ARTIFACT", "").strip(),
            full_suite_reference_output=Path(
                os.environ.get("INPUT_FULL_SUITE_REFERENCE_OUTPUT", "ci-full-suite-reference.json")
            ),
            lane_selection_artifact=os.environ.get("INPUT_LANE_SELECTION_ARTIFACT", "").strip(),
            work_selection_artifact=os.environ.get("INPUT_WORK_SELECTION_ARTIFACT", "").strip(),
            impact_comparisons=TypeAdapter(list[ImpactComparison]).validate_json(
                os.environ.get("INPUT_IMPACT_COMPARISONS_JSON", "[]")),
            sticky_phase=os.environ.get("INPUT_STICKY_PHASE") or None,
            publisher_job=os.environ.get("INPUT_PUBLISHER_JOB", ""),
            sticky_key=os.environ.get("INPUT_STICKY_KEY", "").strip(),
            sticky_workflow=os.environ.get("INPUT_STICKY_WORKFLOW", "").strip(),
            job_dependencies=TypeAdapter(dict[str, list[str]]).validate_json(
                os.environ.get("INPUT_JOB_DEPENDENCIES_JSON", "{}")),
            analyze_critical_path=os.environ.get("INPUT_ANALYZE_CRITICAL_PATH", "false").lower() == "true",
        )


def _write_outputs(config: ActionConfig, report_json: str, markdown: str, prometheus: str) -> None:
    for path, body in (
        (config.report_output, report_json),
        (config.markdown_output, markdown),
        (config.prometheus_output, prometheus),
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body, encoding="utf-8")

    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if config.append_summary and summary_path:
        with Path(summary_path).open("a", encoding="utf-8") as summary:
            summary.write(markdown + "\n")

    append_outputs(**{"report-file": str(config.report_output), "markdown-file": str(config.markdown_output),
                      "prometheus-file": str(config.prometheus_output)})


def _write_reference(config: ActionConfig, reference: FullSuiteReferenceV1) -> None:
    """Leave the reference for the action's upload step, which only runs when this output is set."""
    config.full_suite_reference_output.parent.mkdir(parents=True, exist_ok=True)
    config.full_suite_reference_output.write_text(reference.model_dump_json(indent=2) + "\n", encoding="utf-8")
    append_outputs(**{"full-suite-reference-file": str(config.full_suite_reference_output)})


def _explanation(client: GitHubActionsClient, name: str, run: GitHubRunV1) -> SelectionExplanation | None:
    """This run's newest explanation, or None when there is none or its plan fell back."""
    for artifact in client.list_artifacts(name, run_id=run.id):
        if artifact.from_same_repository:
            from pytest_selective.impact_models import ExplanationUnavailable, SelectionExplanation
            explanation = TypeAdapter(SelectionExplanation | ExplanationUnavailable).validate_json(client.read_single_file_artifact(artifact.id))
            return explanation if isinstance(explanation, SelectionExplanation) else None
    return None


def _references(
    client: GitHubActionsClient, name: str, run: GitHubRunV1, total_files: int
) -> list[FullSuiteReferenceV1]:
    """
    The newest comparable references from other same-repository runs, newest first.

    An unreadable reference (another format, a broken upload) is skipped rather than hiding the
    ones behind it, and so is one whose suite size no longer matches this run's.
    """
    references: list[FullSuiteReferenceV1] = []
    candidates = [artifact for artifact in client.list_artifacts(name, recent_pages=1)
                  if artifact.from_same_repository and artifact.workflow_run is not None
                  and artifact.workflow_run.id != run.id][:REFERENCE_CANDIDATE_LIMIT]
    throttled = False
    while candidates and len(references) < REFERENCE_SAMPLE and not throttled:
        count = REFERENCE_SAMPLE - len(references)
        batch, candidates = candidates[:count], candidates[count:]
        for artifact, content in zip(batch, client.read_artifacts([item.id for item in batch]), strict=True):
            try:
                if isinstance(content, Exception):
                    raise content
                reference = FullSuiteReferenceV1.model_validate_json(content)
            except Exception as error:
                print(f"::warning::Skipped unreadable full-suite reference {artifact.id}: {error}")
                if isinstance(error, httpx.HTTPStatusError) and error.response.status_code in {403, 429}:
                    throttled = True
                continue
            if abs(reference.total_files - total_files) <= REFERENCE_SIZE_TOLERANCE * total_files:
                references.append(reference)
    return references


def _test_selection(client: GitHubActionsClient, config: ActionConfig, run: GitHubRunV1) -> SelectionSectionV1 | None:
    """
    The sticky's test-selection section, when this run planned its tests with an explanation.

    Explicit artifact inputs enable collection independently of publication. Anything missing leaves the section out or its
    saving unknown, with a warning; it never costs the rest of the report.
    """
    if not config.test_selection_artifact:
        return None
    try:
        explanation = _explanation(client, config.test_selection_artifact, run)
    except Exception as error:
        print(f"::warning::Test selection section unavailable: {error}")
        return None
    if explanation is None:
        return None
    references: list[FullSuiteReferenceV1] = []
    if config.full_suite_reference_artifact and explanation.selected < explanation.total:
        try:
            references = _references(client, config.full_suite_reference_artifact, run, explanation.total)
        except Exception as error:
            print(f"::warning::Full-suite references unavailable; the saving is unknown: {error}")
    from ci_esta.ci_observability.python_selection_models import SelectionSectionV1
    return SelectionSectionV1(explanation=explanation, pytest=pytest_timings(config.extensions), references=references)


def _lane_selection(
    client: GitHubActionsClient, config: ActionConfig, run: GitHubRunV1, latest_jobs: list[GitHubJobV1]
) -> LaneSelectionSectionV1 | None:
    """
    The sticky's lane section, when this run uploaded a pytest-selective lane plan.

    A fork's upload is ignored, like its selection explanation. What skipping saved is read from
    the default branch's last green push run; without one the section still renders, unpriced.
    Anything missing is a warning; it never costs the rest of the report.
    """
    if not config.lane_selection_artifact:
        return None
    try:
        artifact = next(
            (
                artifact
                for artifact in client.list_artifacts(config.lane_selection_artifact, run_id=run.id)
                if artifact.from_same_repository
            ),
            None,
        )
        if artifact is None:
            return None
        from pytest_selective.ci import LanePlan

        from ci_esta.ci_observability.lanes import skipped_reference
        from ci_esta.ci_observability.python_selection_models import LaneSelectionSectionV1
        plan = LanePlan.model_validate_json(client.read_single_file_artifact(artifact.id))
    except Exception as error:
        print(f"::warning::Lane selection section unavailable: {error}")
        return None
    if all(plan.lanes.values()) or run.workflow_id is None:
        return LaneSelectionSectionV1(plan=plan)
    try:
        reference_run = client.latest_successful_push_run(run.workflow_id, client.default_branch())
        reference = (
            skipped_reference(latest_jobs, reference_run, client.list_jobs(reference_run.id, include_all_attempts=False))
            if reference_run is not None and reference_run.id != run.id
            else None
        )
    except Exception as error:
        print(f"::warning::Skipped-lane cost unavailable: {error}")
        reference = None
    return LaneSelectionSectionV1(plan=plan, reference=reference)


def _work_selection(client: GitHubActionsClient, config: ActionConfig, run: GitHubRunV1) -> WorkSelectionV1 | None:
    if not config.work_selection_artifact:
        return None
    try:
        for artifact in client.list_artifacts(config.work_selection_artifact, run_id=run.id):
            if not artifact.from_same_repository:
                continue
            plan = WorkSelectionV1.model_validate_json(client.read_single_file_artifact(artifact.id))
            # Artifacts from an earlier attempt or another revision cannot explain this run.
            if (plan.run_id, plan.run_attempt, plan.head_sha) != (run.id, run.run_attempt, run.head_sha):
                raise ValueError("work selection does not match source run/attempt/head")
            return plan
    except Exception as error:
        print(f"::warning::Work selection section unavailable: {error}")
    return None


def _own_reference(
    report: CiObservabilityReportV1, config: ActionConfig, run: GitHubRunV1, observed_at: datetime
) -> FullSuiteReferenceV1 | None:
    """
    This run's timings as a future baseline, when it is one.

    It must be green, so a startup crash cannot pose as a fast suite, and its change must have
    reached every test, so nothing forced the full suite: consumers force it for coverage,
    schedules, dispatches and labels, all of which time something other than a PR run.
    """
    section = report.test_selection
    if section is None or not config.full_suite_reference_artifact or run.head_branch is None:
        return None
    pytest = section.pytest
    if not section.explanation.natural_full_suite or pytest is None:
        return None
    if not pytest.wall_seconds or not pytest.total_test_seconds:
        return None
    gates = report.required_gates
    if not gates or not all(gate.matched and gate.conclusion == "success" for gate in gates):
        return None
    return FullSuiteReferenceV1(
        timings=pytest,
        total_files=section.explanation.total,
        run_id=run.id,
        head_branch=run.head_branch,
        recorded_at=observed_at,
    )


def _publisher_job_id(config: ActionConfig, jobs: list[GitHubJobV1]) -> int | None:
    """Match only an active job. A workflow_run observer has its own unrelated job ID."""
    if config.publisher_job:
        matches = [job for job in jobs if job.name == config.publisher_job]
    elif (os.getenv("GITHUB_RUN_ID"), os.getenv("GITHUB_RUN_ATTEMPT")) == (
        str(config.run_id), str(config.run_attempt)
    ):
        check_id = os.getenv("CI_ESTA_CHECK_RUN_ID")
        runner = os.getenv("RUNNER_NAME")
        if check_id:
            matches = [job for job in jobs if str(job.id) == check_id]
        else:
            matches = [job for job in jobs if runner and job.runner_name == runner and job.status == "in_progress"]
    else:
        return None
    return matches[0].id if len(matches) == 1 and matches[0].status == "in_progress" else None


def _usual_time(client: GitHubActionsClient, config: ActionConfig, run: GitHubRunV1) -> dict[str, JsonValue]:
    """How long recent passing runs of this workflow took, for the board to state or compare with."""
    started = run.run_started_at if run.run_attempt > 1 and run.run_started_at else run.created_at
    workflow = run.workflow_id or (Path(run.path).name if run.path else None)
    gates = tuple(gate.job_name for gate in config.gate_selectors if isinstance(gate, ActionsJobGateSelectorV1) and gate.job_name)
    if any(isinstance(gate, CommitStatusGateSelectorV1) for gate in config.gate_selectors):
        usual = Prediction(reason="a commit status is required, and its earlier times are not recorded")
    elif len(gates) < len(config.gate_selectors):
        usual = Prediction(reason="a required check is named by its runner, and earlier runs are not recorded that way")
    elif workflow is None:
        usual = Prediction(reason="workflow unknown")
    else:
        usual = fetch_prediction(client, workflow=workflow, target_started_at=started, required_gate_names=gates, exclude_run_id=run.id)
    return usual.model_dump(mode="json")


def publish_progress(client: GitHubActionsClient, config: ActionConfig, observed_at: datetime) -> None:
    """The start job has no dependency on planning. Plan runs after all planners."""
    if not config.post_sticky:
        return
    source = client.get_run(config.run_id)
    if (source.run_attempt != config.run_attempt or source.status == "completed"
            or config.commit_sha and source.head_sha != config.commit_sha
            or config.sticky_workflow and source.name != config.sticky_workflow):
        return
    if config.pull_request_number is None and source.event is not None and source.event not in PR_EVENTS:
        return

    jobs: list[GitHubJobV1] = []
    if config.sticky_phase == StickyPhase.PLAN:
        jobs = client.list_jobs(source.id, include_all_attempts=False, run_attempt=source.run_attempt)

    pull_request_number = config.pull_request_number
    if pull_request_number is None:
        resolution = resolve_pull_request_number(client, source, jobs)
        pull_request_number = resolution.number
        if pull_request_number is None:
            if resolution.reason is not None:
                print(f"::warning::CI observability sticky skipped: {resolution.reason}")
            return

    selection, measurements, unproven = None, [], []
    extensions = {PREDICTION_EXTENSION: _usual_time(client, config, source)}
    if config.sticky_phase == StickyPhase.PLAN:
        from ci_esta.ci_observability.efficiency import collect_measurements

        measurements, unproven = collect_measurements(client, source, jobs)
        if record := read_lane_record(client, source, jobs, measurements):
            extensions[LANES_EXTENSION] = record.model_dump(mode="json", by_alias=True)
        selection = _test_selection(client, config, source)
    report = build_report(
        repository=config.repository, pull_request_number=pull_request_number, run=source, latest_jobs=jobs,
        billing_jobs=[], commit_statuses=[], gate_selectors=[], observed_at=observed_at, extensions=extensions,
        test_selection=selection).model_copy(update={"measurements": measurements, "measurement_errors": unproven})
    marker = sticky_marker(config.sticky_key)
    comment_id = client.upsert_sticky(
        pull_request_number,
        marker,
        render_markdown(report, marker, phase=config.sticky_phase),
        sticky_snapshot(report, config.sticky_phase),
        head_sha=source.head_sha,
    )
    if comment_id is None and client.last_sticky_skip_reason is not None:
        print(f"::notice::CI progress sticky skipped: {client.last_sticky_skip_reason}")


def _load_attempt_jobs(
    client: GitHubActionsClient,
    config: ActionConfig,
    run_metadata: GitHubRunV1,
    *,
    older_attempt: bool,
    errors: list[str],
) -> list[GitHubJobV1]:
    try:
        latest_jobs = client.list_jobs(config.run_id, include_all_attempts=False)
        needs_exact_attempt = older_attempt or any(job.run_attempt != config.run_attempt for job in latest_jobs)
        if needs_exact_attempt:
            latest_jobs = client.list_jobs(
                config.run_id, include_all_attempts=False, run_attempt=config.run_attempt
            )
        if any(job.run_attempt != config.run_attempt for job in latest_jobs):
            raise ValueError("job attempts do not match the requested report identity")
        # The generic job listing can lag a workflow_run:completed event.
        # Use the exact-attempt endpoint once; preserve the useful original
        # snapshot if refreshing fails, with its inconsistency made visible.
        if not needs_exact_attempt and run_metadata.status == "completed" and (
            not latest_jobs or any(job.status != "completed" for job in latest_jobs)
        ):
            try:
                refreshed = client.list_jobs(
                    config.run_id, include_all_attempts=False, run_attempt=config.run_attempt
                )
                if latest_jobs and not refreshed:
                    raise ValueError("refreshed job list is empty")
                if any(job.run_attempt != config.run_attempt for job in refreshed):
                    raise ValueError("refreshed job attempts do not match the requested report identity")
                latest_jobs = refreshed
            except Exception as error:
                errors.append(f"completed source run job refresh unavailable: {error}")
        if run_metadata.status == "completed" and any(job.status != "completed" for job in latest_jobs):
            errors.append("completed source run still has nonterminal jobs after exact-attempt refresh")
        return latest_jobs
    except Exception as error:
        errors.append(f"latest-attempt jobs unavailable: {error}")
        return []


def _collect_report(
    client: GitHubActionsClient,
    config: ActionConfig,
    observed_at: datetime,
) -> tuple[CiObservabilityReportV1, int | None, str | None, FullSuiteReferenceV1 | None]:
    errors: list[str] = []
    pull_request_number = config.pull_request_number
    sticky_skip_reason: str | None = None
    try:
        run_metadata = client.get_run(config.run_id)
        older_attempt = run_metadata.run_attempt != config.run_attempt
        if older_attempt:
            run_metadata = client.get_run(config.run_id, run_attempt=config.run_attempt)
        if run_metadata.run_attempt != config.run_attempt or (
            config.commit_sha and run_metadata.head_sha != config.commit_sha
        ):
            raise ValueError("source run attempt/head does not match the requested report identity")
        job_dependencies = config.job_dependencies
        latest_jobs = _load_attempt_jobs(
            client, config, run_metadata, older_attempt=older_attempt, errors=errors
        )
        wants_sticky = config.post_sticky and (
            not config.sticky_workflow or run_metadata.name == config.sticky_workflow
        )
        if pull_request_number is None and wants_sticky:
            resolution = resolve_pull_request_number(client, run_metadata, latest_jobs)
            pull_request_number = resolution.number
            sticky_skip_reason = resolution.reason
        from ci_esta.ci_observability.efficiency import collect_measurements

        # Both reads depend on the validated attempt snapshot. Keep workflow expansion
        # serial within its own worker and reuse the existing bounded artifact downloader.
        with ThreadPoolExecutor(max_workers=1) as pool:
            graph = None
            if config.analyze_critical_path and not job_dependencies:
                graph = pool.submit(client.workflow_dependencies, run_metadata, latest_jobs)
            measurements, measurement_errors = collect_measurements(client, run_metadata, latest_jobs)
            if graph is not None:
                try:
                    job_dependencies = graph.result()
                except Exception as error:
                    errors.append(f"critical-path graph unavailable: {error}")
        try:
            # On a first attempt, latest jobs already ARE the whole attempt history.
            # Retain the separate read for reruns and reports of older attempts.
            billing_jobs = latest_jobs if not older_attempt and run_metadata.run_attempt == 1 else client.list_jobs(
                config.run_id, include_all_attempts=True
            )
        except Exception as error:
            billing_jobs = latest_jobs
            errors.append(f"all-attempt jobs unavailable; latest attempt only: {error}")
        # A later all-attempt listing must not downgrade terminal evidence from
        # the same job/attempt back to an accrued duration or a running verdict.
        completed_jobs = {(job.id, job.run_attempt): job for job in latest_jobs if job.status == "completed"}
        billing_jobs = [
            completed_jobs.get((job.id, job.run_attempt), job) if job.status != "completed" else job
            for job in billing_jobs
        ]
        children = linked_worker_runs(client, run_metadata, billing_jobs, errors)
        billing_jobs = [*billing_jobs, *(job for child in children for job in child.jobs)]
        overlapping_prior_runs: list[GitHubRunJobsV1] = []
        if (
            pull_request_number is not None
            and run_metadata.workflow_id is not None
            and run_metadata.head_branch is not None
        ):
            try:
                prior_runs = client.list_overlapping_prior_runs(
                    run_metadata,
                    pull_request_number,
                )
                for prior_run in prior_runs:
                    try:
                        prior_jobs = client.list_jobs(
                            prior_run.id,
                            include_all_attempts=True,
                        )
                    except Exception as error:
                        errors.append(f"overlapping prior run {prior_run.id} jobs unavailable: {error}")
                        continue
                    overlapping_prior_runs.append(GitHubRunJobsV1(run=prior_run, jobs=prior_jobs))
            except Exception as error:
                errors.append(f"overlapping prior runs unavailable: {error}")
        test_selection = _test_selection(client, config, run_metadata)
        lane_selection = _lane_selection(client, config, run_metadata, latest_jobs)
        statuses = []
        if any(isinstance(selector, CommitStatusGateSelectorV1) for selector in config.gate_selectors):
            try:
                statuses = client.list_commit_statuses(run_metadata.head_sha)
            except Exception as error:
                errors.append(f"commit statuses unavailable: {error}")
        extensions = dict(config.extensions)
        extensions.pop(LANES_EXTENSION, None)
        extensions.pop("ci-esta.publisher-job-id", None)
        extensions.pop("ci-esta.run-conclusion", None)
        extensions.pop(PREDICTION_EXTENSION, None)
        if config.post_sticky and pull_request_number is not None:
            extensions[PREDICTION_EXTENSION] = _usual_time(client, config, run_metadata)
        if run_metadata.conclusion:
            extensions["ci-esta.run-conclusion"] = run_metadata.conclusion
        if publisher := _publisher_job_id(config, latest_jobs):
            extensions["ci-esta.publisher-job-id"] = publisher
        if record := read_lane_record(client, run_metadata, latest_jobs, measurements):
            extensions[LANES_EXTENSION] = record.model_dump(mode="json", by_alias=True)
        report = build_report(
            repository=config.repository,
            pull_request_number=pull_request_number,
            run=run_metadata,
            latest_jobs=latest_jobs,
            billing_jobs=billing_jobs,
            commit_statuses=statuses,
            gate_selectors=config.gate_selectors,
            observed_at=observed_at,
            overlapping_prior_runs=overlapping_prior_runs,
            collection_errors=errors,
            repository_signals=config.repository_signals,
            extensions=extensions,
            runner_sku_rates=config.runner_sku_rates,
            pricing_plugins=config.pricing_plugins,
            test_selection=test_selection,
            lane_selection=lane_selection,
            job_dependencies=job_dependencies,
        )
        for child in children:
            if child.jobs[0].parent_run_attempt == run_metadata.run_attempt:
                extra, issues = collect_measurements(client, child.run, child.jobs)
                measurements.extend(extra)
                measurement_errors.extend(f"worker {child.run.id}: {issue}" for issue in issues)
        report = report.model_copy(update={"measurements": measurements, "measurement_errors": measurement_errors,
                                           "work_selection": _work_selection(client, config, run_metadata),
                                           "measured_impact": collect_impact(
                                               client, config.impact_comparisons, rates=config.runner_sku_rates,
                                               pricing_plugins=config.pricing_plugins)})
        from ci_esta.ci_observability.allocation import collect
        private = run_metadata.repository.private if run_metadata.repository else None
        evidence = collect_evidence(report, run_metadata.path, config.runner_sku_rates, private, config.pricing_plugins)
        samples = evidence_jobs(evidence.values())
        if evidence:
            extensions = {**report.extensions, EXTENSION: {
                name: data.model_dump(mode="json") for name, data in evidence.items()
            }}
            cost = _runner_cost(report.billing_jobs, config.runner_sku_rates, private,
                                pricing_plugins=config.pricing_plugins, evidence=samples)
            report = report.model_copy(update={"extensions": extensions, "runner_cost": cost})
        job_markers: JobMarkers = {}

        def read_job_log(job_id: int) -> str:
            log = client.job_log(job_id, max_bytes=16 * 1024 * 1024)
            if markers := parse_operation_markers(log):
                job_markers[job_id] = markers
            return log

        allocated_jobs = collect(report.billing_jobs, config.runner_sku_rates, os.environ.get("INPUT_RUNNER_PROMETHEUS_URL"),
                                 os.environ.get("INPUT_RUNNER_NAMESPACE") or "arc-runners",
                                 repository_private=private, evidence=samples,
                                 pricing_plugins=config.pricing_plugins,
                                 resource_steps=set(os.environ.get("INPUT_RUNNER_CPU_LOG_STEPS", "").splitlines()),
                                 read_job_log=read_job_log,
                                 run_id=report.provenance.run_id)
        allocated_by_key = {
            (job.job_id, job.run_attempt): job.cpu_allocation
            for job in allocated_jobs
            if job.cpu_allocation is not None and job.source_run_id is None
        }
        latest_with_cpu = [
            job.model_copy(update={"cpu_allocation": alloc})
            if (alloc := allocated_by_key.get((job.job_id, job.run_attempt))) is not None
            else job
            for job in report.latest_attempt_jobs
        ]
        report = report.model_copy(update={"billing_jobs": allocated_jobs, "latest_attempt_jobs": latest_with_cpu})
        report = with_operation_markers(report, job_markers)
        reference_to_record = _own_reference(report, config, run_metadata, observed_at)
        return report, pull_request_number, sticky_skip_reason, reference_to_record
    except Exception as error:
        report = build_unavailable_report(
            repository=config.repository,
            run_id=config.run_id,
            run_attempt=config.run_attempt,
            head_sha=config.commit_sha,
            pull_request_number=pull_request_number,
            observed_at=observed_at,
            error=f"report collection unavailable: {error}",
            repository_signals=config.repository_signals,
        )
        return report, pull_request_number, sticky_skip_reason, None


def _publish_sticky_report(
    client: GitHubActionsClient,
    config: ActionConfig,
    report: CiObservabilityReportV1,
    *,
    marker: str,
    markdown: str,
    pull_request_number: int | None,
    sticky_skip_reason: str | None,
) -> None:
    if not (
        config.post_sticky
        and (not config.sticky_workflow or report.provenance.workflow_name == config.sticky_workflow)
    ):
        return
    if pull_request_number is not None:
        try:
            comment_id = client.upsert_sticky(
                pull_request_number,
                marker,
                markdown,
                sticky_snapshot(report),
                head_sha=report.provenance.head_sha,
            )
            if comment_id is None and client.last_sticky_skip_reason is not None:
                print(f"::notice::CI observability sticky skipped: {client.last_sticky_skip_reason}")
        except Exception as error:
            print(f"::warning::CI observability sticky unavailable: {sticky_error_detail(error)}")
    elif sticky_skip_reason is not None:
        print(f"::warning::CI observability sticky skipped: {sticky_skip_reason}")


def run(config: ActionConfig, observed_at: datetime) -> int:
    started = perf_counter()
    client = GitHubActionsClient(config.repository, config.github_token, config.api_url,
                                workflow_source_token=config.workflow_source_token, snapshot_artifacts=True)
    if config.sticky_phase in (StickyPhase.START, StickyPhase.PLAN):
        try:
            publish_progress(client, config, observed_at)
        except httpx.HTTPStatusError as error:
            print(f"::warning::CI progress unavailable ({sticky_error_detail(error)})")
        except Exception as error:
            print(f"::warning::CI progress unavailable ({type(error).__name__})")
        finally:
            client.close()
        return 0

    report, pull_request_number, sticky_skip_reason, reference_to_record = _collect_report(
        client, config, observed_at
    )

    if history := os.environ.get("INPUT_RUNNER_SIZING_HISTORY", "").strip():
        try:
            from ci_esta.ci_observability.sizing.sticky import with_sizing_history

            report = with_sizing_history(report, Path(history), rates=config.runner_sku_rates,
                                         pricing_plugins=config.pricing_plugins)
        except Exception as error:
            # Optional history must never suppress the current report or echo private report data.
            print(f"::warning::Runner sizing history unavailable ({type(error).__name__})")

    collected = perf_counter()
    report_json = report.model_dump_json(indent=2) + "\n"
    marker = sticky_marker(config.sticky_key)
    markdown = render_markdown(report, marker)
    prometheus = render_prometheus(report)
    _write_outputs(config, report_json, markdown, prometheus)
    if reference_to_record is not None:
        _write_reference(config, reference_to_record)

    rendered = perf_counter()
    _publish_sticky_report(
        client,
        config,
        report,
        marker=marker,
        markdown=markdown,
        pull_request_number=pull_request_number,
        sticky_skip_reason=sticky_skip_reason,
    )
    client.close()
    print(json.dumps({"reporter_seconds": {"collect": round(collected - started, 3),
                                           "render": round(rendered - collected, 3),
                                           "publish": round(perf_counter() - rendered, 3)}}))
    print(
        json.dumps(
            {
                "schema_version": report.schema_version,
                "collection_status": report.collection_status,
                "run_id": report.provenance.run_id,
                # Say why a report is partial where the reader looks first.
                **({"collection_errors": report.collection_errors} if report.collection_errors else {}),
            }
        )
    )
    return 0


def main() -> int:
    return run(ActionConfig.from_environment(), datetime.now(timezone.utc))


if __name__ == "__main__":  # pragma: no cover - exercised by the action wrapper
    raise SystemExit(main())
