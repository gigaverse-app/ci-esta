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


class MultiAPI(GitHubActionsClient):
    """Fake client serving arbitrary lane-explanation artifacts for multi-resolver tests."""

    def __init__(self, artifacts_and_payloads: list[tuple[int, str, bytes, bool]]):
        self._repository = "o/r"
        self.uploads = [
            artifact(aid, 10, fork=fork).model_copy(update={"name": name})
            for aid, name, _payload, fork in artifacts_and_payloads
        ]
        self.payloads = {aid: payload for aid, _name, payload, _fork in artifacts_and_payloads}

    def artifact_snapshot(self, run_id):
        assert run_id == 10
        return self.uploads

    def read_single_file_artifact(self, artifact_id):
        return self.payloads[artifact_id]


def _lane_payload(lanes: list[dict], *, planner_job: str = "Plan", **overrides) -> bytes:
    return json.dumps({
        "schema": "ci-esta/lanes/v1",
        "repository": "o/r",
        "run_id": 10,
        "run_attempt": 2,
        "head_sha": RUN.head_sha,
        "planner_job": planner_job,
        "lanes": lanes,
        **overrides,
    }).encode()


def test_read_lane_record_merges_multiple_suffixed_artifacts_and_preserves_legacy() -> None:
    contract_planner = PLANNER.model_copy(update={"id": 4, "name": "Contract plan"})
    contracts_job = PLANNER.model_copy(update={"id": 5, "name": "Contracts", "conclusion": "success"})
    jobs = [*JOBS, contract_planner, contracts_job]
    contracts_lane = {
        "key": "contracts",
        "job_name": "Contracts",
        "decision": "execute",
        "reason_code": "no_pr_runs",
        "source": None,
    }
    proof_with_seconds = PROOF.model_copy(update={
        "lanes": [PROOF.lanes[0].model_copy(update={"source_seconds": 42})],
    })

    # Two distinct suffixed artifacts (even from two separate passing planner jobs) merge cleanly.
    api = MultiAPI([
        (20, "ci-esta-lanes-Test-CI-111111111111-2", _lane_payload([LANE], planner_job="Plan"), False),
        (21, "ci-esta-lanes-Test-CI-222222222222-2", _lane_payload([contracts_lane], planner_job="Contract plan"), False),
        # Non-matching suffix (not 12 lowercase hex chars) must be ignored cleanly.
        (22, "ci-esta-lanes-Test-CI-nothex-2", b"{not valid json", False),
    ])
    merged = read_lane_record(api, RUN, jobs, [proof_with_seconds])
    assert merged is not None
    assert [(lane.key, lane.decision) for lane in merged.lanes] == [
        ("tests", "reused"),
        ("contracts", "execute"),
    ]
    assert merged.lanes[0].source.duration_seconds == 42

    # Legacy unsuffixed artifact remains accepted alongside suffixed artifacts.
    legacy_plus_suffixed = MultiAPI([
        (30, "ci-esta-lanes-Test-CI-2", _lane_payload([LANE]), False),
        (31, "ci-esta-lanes-Test-CI-abcdef012345-2", _lane_payload([contracts_lane]), False),
    ])
    merged_legacy = read_lane_record(legacy_plus_suffixed, RUN, jobs, [proof_with_seconds])
    assert merged_legacy is not None
    assert [lane.key for lane in merged_legacy.lanes] == ["tests", "contracts"]


def test_read_lane_record_skips_malformed_individual_artifact_without_dropping_valid_sibling() -> None:
    contracts_job = PLANNER.model_copy(update={"id": 5, "name": "Contracts", "conclusion": "success"})
    jobs = [*JOBS, contracts_job]
    contracts_lane = {
        "key": "contracts",
        "job_name": "Contracts",
        "decision": "execute",
        "reason_code": "no_pr_runs",
        "source": None,
    }
    api = MultiAPI([
        (20, "ci-esta-lanes-Test-CI-aaaaaaaaaaaa-2", b"{corrupt", False),
        (21, "ci-esta-lanes-Test-CI-bbbbbbbbbbbb-2", _lane_payload([contracts_lane], run_id=999), False),
        (22, "ci-esta-lanes-Test-CI-cccccccccccc-2", _lane_payload([contracts_lane]), False),
    ])
    record = read_lane_record(api, RUN, jobs, [])
    assert record is not None
    assert [lane.key for lane in record.lanes] == ["contracts"]


def test_read_lane_record_rejects_colliding_duplicate_lane_keys_across_artifacts_fail_closed() -> None:
    contracts_job = PLANNER.model_copy(update={"id": 5, "name": "Contracts", "conclusion": "success"})
    jobs = [*JOBS, contracts_job]
    tests_exec = {
        "key": "tests",
        "job_name": "Tests",
        "decision": "execute",
        "reason_code": "receipt_mismatch",
        "source": None,
    }
    contracts_exec = {
        "key": "contracts",
        "job_name": "Contracts",
        "decision": "execute",
        "reason_code": "no_pr_runs",
        "source": None,
    }

    # When every lane key collides across two valid artifacts, fail closed to None.
    all_colliding = MultiAPI([
        (20, "ci-esta-lanes-Test-CI-111111111111-2", _lane_payload([tests_exec]), False),
        (21, "ci-esta-lanes-Test-CI-222222222222-2", _lane_payload([tests_exec]), False),
    ])
    assert read_lane_record(all_colliding, RUN, jobs, []) is None

    # Partial collision drops only the colliding key fail-closed and preserves unambiguous lanes.
    partial_collision = MultiAPI([
        (20, "ci-esta-lanes-Test-CI-111111111111-2", _lane_payload([tests_exec]), False),
        (21, "ci-esta-lanes-Test-CI-222222222222-2", _lane_payload([tests_exec, contracts_exec]), False),
    ])
    record = read_lane_record(partial_collision, RUN, jobs, [])
    assert record is not None
    assert [lane.key for lane in record.lanes] == ["contracts"]

    # Duplicate exact artifact name in snapshot fails closed.
    duplicate_artifact_name = MultiAPI([
        (20, "ci-esta-lanes-Test-CI-111111111111-2", _lane_payload([contracts_exec]), False),
        (21, "ci-esta-lanes-Test-CI-111111111111-2", _lane_payload([contracts_exec]), False),
    ])
    assert read_lane_record(duplicate_artifact_name, RUN, jobs, []) is None
