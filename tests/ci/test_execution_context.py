"""Dynamic coverage is part of a receipt, while failures retain a stable job identity."""

import json
import os
import subprocess
import tempfile
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
ACTION = ROOT / "actions/resolve-lane-evidence"


def _run_admission(
    context: str,
    prior_context: str,
    *,
    later_failure: bool = False,
    attempt: int = 1,
    selected: dict | None = None,
) -> dict:
    script = yaml.safe_load((ACTION / "action.yml").read_text())["runs"]["steps"][0]["with"]["script"]
    harness = r"""
const input = JSON.parse(process.env.CONTEXT_CASE);
const {validationReceipt} = require(process.env.GITHUB_ACTION_PATH + '/inputs.cjs');
const {strictGithub} = require(process.env.GITHUB_REST_FAKE);
const head = 'f'.repeat(40), base = '0'.repeat(40), merge = 'a'.repeat(40);
const previous = validationReceipt(`commit ${merge}`, input.prior);
const other = validationReceipt(`commit ${merge}`, 'different failed scope');
const now = Date.now();
const run = (id, conclusion, sha) => ({id, workflow_id:55, head_sha:sha, status:'completed',
  conclusion, run_attempt:1, event:'pull_request', pull_requests:[{number:42}],
  updated_at:new Date(now - (3-id)*60000).toISOString()});
const runs = [run(1, 'success', head)];
if (input.failure) runs.unshift(run(2, 'failure', 'e'.repeat(40)));
const jobs = {
  1:[{id:101,name:'Validation', conclusion:'success',
    started_at:new Date(now - 90000).toISOString(), completed_at:new Date(now - 60000).toISOString(),
    steps:[{name:previous, conclusion:'success'}]}],
  2:[{name:'Validation', conclusion:'failure', steps:[{name:other, conclusion:'skipped'}]}],
};
const github = strictGithub({
  git:{getCommit:async()=>{throw Error('use exact merge fallback');}},
  actions:{
    getWorkflowRun:async({run_id})=>({data:run_id===9999 ? {id:9999,workflow_id:55} : runs.find(r=>r.id===run_id)}),
    listWorkflowRuns:async()=>({data:{workflow_runs:runs}}),
    listJobsForWorkflowRun:async({run_id})=>({data:{jobs:jobs[run_id]}}),
  },
  checks:{listForRef:async()=>({data:{check_runs:[]}})},
  repos:{getCommit:async()=>({data:{parents:[]}}),compareCommitsWithBasehead:async()=>({data:{status:'diverged'}})},
});
const outputs = {}, warnings = [];
const core = {setOutput:(key,value)=>outputs[key]=value,warning:message=>warnings.push(message),info:()=>{}};
const context = {eventName:'pull_request',runId:9999,repo:{owner:'o',repo:'r'},payload:{pull_request:{
  number:42,base:{sha:base},head:{sha:head,ref:'branch',repo:{full_name:'o/r'}}}}};
const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
new AsyncFunction('github','context','core','require','process','getOctokit',input.script)(
  github,context,core,require,process,()=>{throw Error('unexpected dependency client');}
).then(()=>console.log(JSON.stringify({outputs,warnings,expectedReceipt:previous}))).catch(error=>{console.error(error);process.exit(1);});
"""
    with tempfile.TemporaryDirectory() as directory:
        plan = Path(directory) / "selection.json"
        plan.write_text(json.dumps({"lanes": selected, "reason": "affected source"}))
        result = subprocess.run(
            ["node", "-e", harness],
            env={
                **os.environ,
                "CONTEXT_CASE": json.dumps({"script": script, "prior": prior_context, "failure": later_failure}),
                "GITHUB_ACTION_PATH": str(ACTION),
                "GITHUB_REST_FAKE": str(ROOT / "tests/ci/github_rest_fake.cjs"),
                "GITHUB_RUN_ATTEMPT": str(attempt),
                "GITHUB_JOB": "plan",
                "GITHUB_WORKFLOW": os.environ.get("GITHUB_WORKFLOW", "CI"),
                "PLANNER_JOB": "Plan",
                "RUNNER_TEMP": directory,
                "TESTED_MERGE_SHA": "a" * 40,
                "EVIDENCE_EXECUTION_CONTEXT": context if selected is None else "",
                "SELECTION_KEYS": json.dumps(list(selected) if selected else []),
                "SELECTION": json.dumps(selected),
                "SELECTION_OUTCOME": "success",
                "SELECTION_REPORT": str(plan),
                "EVIDENCE_LANES": '{"tests":"Validation"}',
                "EVIDENCE_INPUT_PATHS": "[]",
                "DEPENDENCY_TOKEN": "",
            },
            capture_output=True,
            text=True,
            check=True,
        )
        parsed = json.loads(result.stdout)
        from ci_esta.measurements import ReuseMeasurement

        measurement_bytes = Path(parsed["outputs"]["measurement-path"]).read_bytes()
        lanes_bytes = Path(parsed["outputs"]["lanes-path"]).read_bytes()
        measurement = ReuseMeasurement.model_validate_json(measurement_bytes)
        assert (measurement.run_id, measurement.run_attempt, measurement.head_sha) == (9999, attempt, "f" * 40)
        assert bool(measurement.lanes) is bool(json.loads(parsed["outputs"]["reused"]))
        assert measurement.receipt == parsed["outputs"]["receipt"]
    # The only intended API failure is the identity lookup, which safely binds the exact merge.
    assert len(parsed["warnings"]) == 1, parsed["warnings"]
    return {
        "outputs": parsed["outputs"],
        "expected_receipt": parsed["expectedReceipt"],
        "measurement_bytes": measurement_bytes,
        "lanes_bytes": lanes_bytes,
    }


def admission(
    context: str, prior_context: str, *, later_failure: bool = False, attempt: int = 1, selected: dict | None = None
) -> dict:
    return _run_admission(context, prior_context, later_failure=later_failure, attempt=attempt, selected=selected)["outputs"]


@pytest.mark.parametrize("context", ["", "library", "integration", '{"library":true,"integration":true}'])
def test_identical_execution_context_reuses_its_success(context: str) -> None:
    assert json.loads(admission(context, context)["reused"]) == {"tests": True}


@pytest.mark.parametrize("prior", ["", "library", "integration"])
def test_narrower_or_unscoped_proof_cannot_validate_combined_work(prior: str) -> None:
    assert json.loads(admission("library+integration", prior)["reused"]) == {}


def test_failure_in_another_context_and_head_revokes_older_success() -> None:
    assert json.loads(admission("library+integration", "library+integration", later_failure=True)["reused"]) == {}


def test_explicit_rerun_executes_even_with_matching_context() -> None:
    assert json.loads(admission("library", "library", attempt=2)["reused"]) == {}


def test_selected_scope_is_bound_into_the_actual_receipt():
    selected = {"api": True, "browser": False}
    context = json.dumps(selected, separators=(",", ":"))
    outputs = admission(context, context, selected=selected)
    assert json.loads(outputs["selection"]) == selected
    assert outputs["context"] == context
    assert outputs["reusable"] is True
    assert json.loads(outputs["reused"]) == {"tests": True}
    assert json.loads(outputs["matrix"]) == ["tests"]
    assert json.loads(admission(context, "broader old coverage", selected=selected)["reused"]) == {}
    assert json.loads(admission(context, context, selected=selected, later_failure=True)["reused"]) == {}
    assert json.loads(admission(context, context, selected=selected, attempt=2)["reused"]) == {}


def test_oversized_execution_context_hashes_full_value_and_bounds_measurement_artifact() -> None:
    """Contexts > 4,000 chars keep full receipt fidelity while bounding ci-esta-reuse-*.json cleanly."""
    import hashlib
    from datetime import datetime, timedelta, timezone

    from ci_esta.ci_observability.efficiency import MEASUREMENT, collect_measurements, unchecked_reuses
    from ci_esta.ci_observability.github import GitHubActionsClient
    from ci_esta.ci_observability.lane_decisions import read_lane_record
    from ci_esta.ci_observability.models import GitHubJobV1, GitHubRunV1
    from tests.ci_observability.builders import artifact
    from tests.ci_observability.efficiency_builders import report as sample_report

    selected_files = [f"tests/pkg_{i:03d}/test_feature_module_{i:03d}.py" for i in range(111)]
    long_context = f"scoped {json.dumps(selected_files, separators=(',', ':'))}"
    assert len(long_context) > 4000

    # A 1-char edit past character 4,000 MUST still change the receipt and refuse reuse.
    tail_edited_context = long_context[:-2] + 'x"]'
    assert long_context[:4000] == tail_edited_context[:4000]
    assert json.loads(admission(long_context, tail_edited_context)["reused"]) == {}

    # Matching oversized context reuses cleanly AND produces a valid <= 4000-char measurement artifact.
    run_result = _run_admission(long_context, long_context)
    outputs = run_result["outputs"]
    measurement_bytes = run_result["measurement_bytes"]
    lanes_bytes = run_result["lanes_bytes"]

    assert outputs["context"] == long_context
    assert outputs["receipt"] == run_result["expected_receipt"]
    assert json.loads(outputs["reused"]) == {"tests": True}

    validated = MEASUREMENT.validate_json(measurement_bytes)
    expected_sha16 = hashlib.sha256(long_context.encode("utf-8")).hexdigest()[:16]
    assert len(validated.execution_context) <= 4000
    assert f"len={len(long_context)}, sha256={expected_sha16}" in validated.execution_context

    now = datetime(2026, 12, 22, tzinfo=timezone.utc)
    run = GitHubRunV1(id=9999, name=os.environ.get("GITHUB_WORKFLOW", "CI"), run_attempt=1, head_sha="f" * 40, created_at=now, status="completed", workflow_id=55)
    current_jobs = [
        GitHubJobV1(id=1, name="Plan", run_attempt=1, status="completed", conclusion="success"),
        GitHubJobV1(id=2, name="Validation", run_attempt=1, status="completed", conclusion="skipped"),
    ]

    class FakeClient(GitHubActionsClient):
        def __init__(self) -> None:
            self._repository = "o/r"
            self._artifacts = [
                artifact(11, 9999).model_copy(update={"name": outputs["measurement-name"]}),
                artifact(12, 9999).model_copy(update={"name": outputs["lanes-name"]}),
            ]

        def list_artifacts(self, name, run_id):
            return self._artifacts

        def artifact_snapshot(self, run_id):
            return self._artifacts

        def read_single_file_artifact(self, artifact_id):
            return measurement_bytes if artifact_id == 11 else lanes_bytes

        def get_run(self, run_id, run_attempt):
            return run.model_copy(update={"id": run_id, "run_attempt": run_attempt})

        def list_jobs(self, run_id, include_all_attempts, run_attempt):
            return [
                GitHubJobV1(
                    id=101,
                    name="Validation",
                    run_attempt=1,
                    status="completed",
                    conclusion="success",
                    started_at=now - timedelta(seconds=30),
                    completed_at=now,
                )
            ]

    client = FakeClient()
    measurements, errors = collect_measurements(client, run, current_jobs)
    assert errors == []
    assert len(measurements) == 1
    assert len(measurements[0].lanes) == 1

    lane_record = read_lane_record(client, run, current_jobs, measurements)
    assert lane_record is not None
    assert [lane.key for lane in lane_record.lanes] == ["tests"]
    assert lane_record.lanes[0].decision == "reused"
    assert lane_record.lanes[0].source.duration_seconds == 30

    minimal_report = sample_report().model_copy(update={
        "measurements": measurements,
        "measurement_errors": errors,
    })
    assert unchecked_reuses(minimal_report) == 0
