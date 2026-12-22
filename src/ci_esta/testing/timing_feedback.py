"""Composite action entrypoint for JUnit scheduling hints."""

from __future__ import annotations

import glob
import json
import os
from pathlib import Path

from ci_esta.ci_observability.models import GitHubPullRequestV1
from ci_esta.measurements import MeasurementIdentity
from ci_esta.testing.junit import junit_report_identity, learn_junit_timings, write_learned_timings
from ci_esta.testing.merged_pr_timings import TimingMeasurements, automatic_name, measurement_name
from ci_esta.testing.timing_artifacts import action_histories, artifact_name, github_client, history_branch
from ci_esta.testing.timing_store import learn_complete_files, learn_with_history


def _event_pull_request() -> GitHubPullRequestV1 | None:
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        return GitHubPullRequestV1.model_validate(event["pull_request"])
    except (KeyError, TypeError, ValueError, OSError):
        return None


def main() -> None:
    reports = [Path(path) for path in sorted(glob.glob(os.environ["INPUT_JUNIT_PATTERN"], recursive=True))]
    output = Path(os.environ["INPUT_TIMING_OUTPUT"])
    if key := os.environ.get("INPUT_HISTORY_KEY"):
        client = github_client()
        try:
            run = client.get_run(int(os.environ["GITHUB_RUN_ID"]),
                                 run_attempt=int(os.environ.get("GITHUB_RUN_ATTEMPT", "1")))
            history = Path(os.environ["RUNNER_TEMP"]) / f"{artifact_name(key)}-{run.id}-{run.run_attempt}.json"
            complete_files = os.environ.get("INPUT_COMPLETE_FILES") == "true"
            observed_only = run.event == "pull_request" and os.environ.get("INPUT_PR_OBSERVATIONS_ONLY") == "true"
            if observed_only:
                learned = learn_complete_files(reports, complete_files)
                write_learned_timings(learned, output)
            else:
                learned = learn_with_history(
                    reports, history=history, key=key, output=output, complete_files=complete_files,
                    # Keep reruns of an old checkout before newer source workflows,
                    # including reporting-only reruns that download earlier reports.
                    observed_at=run.created_at,
                    snapshots=action_histories(client, key), run_id=run.id, attempt=run.run_attempt,
                )
            origin = MeasurementIdentity(run_id=run.id, run_attempt=run.run_attempt, head_sha=run.head_sha)
            pull = _event_pull_request()
            if (os.environ.get("INPUT_MERGED_PR_LEARNING", "true") == "true"
                    and run.event == "pull_request" and pull is not None and not learned.unmapped_cases
                    and all(junit_report_identity(report) == origin for report in reports)):
                # Provenance originates inside pytest, surviving downloads intact.
                # A reporter cannot turn retained XML into this attempt's evidence.
                publisher = os.environ["INPUT_TIMING_ARTIFACT_NAME"]
                measured = TimingMeasurements(
                    key=key, shard=publisher, run_id=run.id, attempt=run.run_attempt,
                    head_sha=run.head_sha, complete_files=True, report_count=len(reports),
                    observed_at=run.created_at, durations=learned.durations, origin=origin, pull_request=pull.number,
                )
                name = automatic_name(key, publisher)
                path = Path(os.environ["RUNNER_TEMP"]) / f"{name}.json"
                path.write_text(measured.model_dump_json(exclude_none=True), encoding="utf-8")
                with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
                    stream.write(f"automatic-path={path}\nautomatic-name={name}\n")
            # This declaration is deliberately explicit: a reporter that downloaded
            # older attempts' XML must not manufacture a fresh producer manifest.
            if os.environ.get("INPUT_FRESH_REPORTS") == "true":
                expected = int(os.environ.get("INPUT_MEASUREMENT_REPORT_COUNT", "1"))
                if expected != len(reports) or learned.unmapped_cases:
                    raise ValueError("observed-only publication requires all expected reports and mapped cases")
                if learned.incomplete_files:
                    raise ValueError(f"these reports cover only part of {', '.join(learned.incomplete_files)}; "
                                     "publish measurements from every shard's reports together")
                measured = TimingMeasurements(
                    key=key, shard=os.environ.get("INPUT_MEASUREMENT_SHARD", "all"),
                    run_id=run.id, attempt=run.run_attempt, head_sha=run.head_sha,
                    complete_files=True,  # learn_complete_files already checked the declaration.
                    report_count=expected, observed_at=run.created_at, durations=learned.durations,
                )
                name = measurement_name(key, measured.shard, run.id, run.run_attempt)
                path = Path(os.environ["RUNNER_TEMP"]) / f"{name}.json"
                path.write_text(measured.model_dump_json(exclude_none=True), encoding="utf-8")
                with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
                    stream.write(f"measurement-path={path}\nmeasurement-name={name}\n")
            publish = (
                os.environ.get("INPUT_HISTORY_PUBLISH", "true") == "true"
                and run.event in {"push", "schedule", "workflow_dispatch"}
                and run.head_branch == history_branch()
                and os.environ.get("GITHUB_REF") == f"refs/heads/{history_branch()}"
            )
            with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
                if not observed_only:
                    stream.write(f"history-path={history}\nhistory-name={artifact_name(key)}\n")
                stream.write(f"publish={str(publish).lower()}\n")
        finally:
            client.close()
    else:
        learned = learn_junit_timings(reports)
        write_learned_timings(learned, output)
    summary = (
        f"Learned {len(learned.durations)} test-file costs from {len(reports)} reports; "
        f"{learned.unmapped_cases} unmapped and {learned.skipped_cases} skipped cases. "
        "These are scheduling hints, not completion or reuse evidence.\n"
    )
    print(summary)
    if destination := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(destination).open("a", encoding="utf-8") as stream:
            stream.write(summary)


if __name__ == "__main__":
    main()
