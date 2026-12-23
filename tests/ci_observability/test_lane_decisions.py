"""Planner explanations cannot promote, revoke or modify validated execution proof."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from ci_esta.ci_observability.efficiency import collect_measurements
from ci_esta.ci_observability.github import GitHubActionsClient
from ci_esta.ci_observability.lane_decisions import read_lane_record
from ci_esta.ci_observability.models import GitHubJobV1, GitHubRunV1
from ci_esta.measurements import ReusedLane, ReuseMeasurement
from tests.ci_observability.builders import artifact

NOW = datetime(2026, 12, 22, tzinfo=timezone.utc)
RUN = GitHubRunV1(id=10, name="Test CI", run_attempt=2, head_sha="a" * 40, created_at=NOW,
                  status="completed", workflow_id=1)
PLANNER = GitHubJobV1(id=2, name="Plan", run_attempt=2, status="completed", conclusion="success")
JOBS = [PLANNER, PLANNER.model_copy(update={"id": 3, "name": "Tests", "conclusion": "skipped"})]
PROOF = ReuseMeasurement(run_id=10, run_attempt=2, head_sha=RUN.head_sha, receipt="Validated inputs",
                         lanes=[ReusedLane(lane="tests", job="Tests", source_run_id=9, source_attempt=1,
                                           source_head_sha="b" * 40, source_job_id=4)])
SOURCE = {"run_id": 9, "run_attempt": 1, "job_url": "https://github.com/o/r/actions/runs/9/job/4",
          "completed_at": None, "duration_seconds": 999}
LANE = {"key": "tests", "job_name": "Tests", "decision": "reused", "reason_code": None, "source": SOURCE}


class API(GitHubActionsClient):
    def __init__(self, *, legacy=False, fork=False, malformed=False, **changes):
        self._repository = "o/r"
        self.uploads = [artifact(1, 10).model_copy(update={"name": "ci-esta-reuse-plan-2"})]
        if not legacy:
            self.uploads.append(artifact(2, 10, fork=fork).model_copy(update={"name": "ci-esta-lanes-Test-CI-2"}))
        self.record = b"{" if malformed else json.dumps({
            "schema": "ci-esta/lanes/v1", "repository": self.repository, "run_id": 10, "run_attempt": 2,
            "head_sha": RUN.head_sha, "planner_job": "Plan", "lanes": [LANE], **changes,
        }).encode()
        self.reads = []

    def list_artifacts(self, name, run_id):
        assert name is None and run_id == 10
        return self.uploads

    def artifact_snapshot(self, run_id):
        assert run_id == 10
        return self.uploads

    def read_single_file_artifact(self, artifact_id):
        self.reads.append(artifact_id)
        return PROOF.model_dump_json().encode() if artifact_id == 1 else self.record

    def get_run(self, run_id, run_attempt):
        assert (run_id, run_attempt) == (9, 1)
        return RUN.model_copy(update={"id": 9, "head_sha": "b" * 40, "run_attempt": 1})

    def list_jobs(self, run_id, include_all_attempts, run_attempt):
        assert (run_id, run_attempt, include_all_attempts) == (9, 1, False)
        return [GitHubJobV1(id=4, name="Tests", run_attempt=1, status="completed", conclusion="success",
                            started_at=NOW - timedelta(seconds=42), completed_at=NOW)]


@pytest.mark.parametrize("changes", [
    {"legacy": True}, {"fork": True}, {"malformed": True}, {"repository": "foreign/repo"}, {"run_id": 9},
    {"run_attempt": 1}, {"planner_job": "Tests"}, {"head_sha": "c" * 40}, {"lanes": [LANE, LANE]},
    {"lanes": [{**LANE, "source": {**SOURCE, "job_url": "https://example.org"}}]},
    {"lanes": [{**LANE, "key": "other"}]}, {"lanes": [{**LANE, "job_name": "Other"}]},
    {"lanes": [{**LANE, "decision": "execute", "job_name": "Unrelated", "key": "unknown",
                "reason_code": "receipt_mismatch", "source": None}]},
    {"lanes": [{**LANE, "decision": "execute", "reason_code": "receipt_mismatch", "source": None}]},
])
def test_bad_or_absent_explanations_leave_valid_proof_intact(changes):
    api = API(**changes)
    records, errors = collect_measurements(api, RUN, JOBS)
    assert not errors and api.reads == [1]
    assert read_lane_record(api, RUN, JOBS, records) is None
    assert records[0].lanes[0].source_seconds == 42


def test_old_reader_ignores_sibling_and_only_verified_job_seconds_reach_report():
    api = API()
    records, errors = collect_measurements(api, RUN, JOBS)
    assert not errors and api.reads == [1]
    record = read_lane_record(api, RUN, JOBS, records)
    assert record.lanes[0].source.duration_seconds == 42
    assert api.reads == [1, 2]
    assert read_lane_record(api, RUN, JOBS, []) is None
    assert read_lane_record(API(lanes=[]), RUN, JOBS, []).lanes == []


def test_execute_is_a_decision_even_when_github_did_not_run_the_job():
    lane = {**LANE, "decision": "execute", "reason_code": "reuse_disabled", "source": None}
    record = read_lane_record(API(lanes=[lane]), RUN, JOBS, [])
    assert record.lanes[0].reason_code == "reuse_disabled"
    assert record.lanes[0].source is None


def test_a_child_of_a_skipped_reusable_workflow_keeps_its_name_when_the_run_has_ended():
    """GitHub lists only the skipped caller, before the end and after it."""
    lane = {**LANE, "job_name": "Tests / Python", "decision": "execute", "reason_code": "no_pr_runs", "source": None}
    for run in (RUN.model_copy(update={"status": "in_progress"}), RUN):
        assert [kept.job_name for kept in read_lane_record(API(lanes=[lane]), run, JOBS, []).lanes] == ["Tests / Python"]


def test_a_receipt_whose_job_is_not_listed_is_unknown_and_not_absent():
    records, errors = collect_measurements(API(), RUN, JOBS[:1])
    assert records[0].lanes == []
    assert errors == ["ci-esta-reuse-plan-2 / tests: its job is not listed in this run"]
