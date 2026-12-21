"""Contract and end-to-end tests for actions/validation-gate."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from tests.ci import test_release_scope_action as release_scope_tests

ROOT = Path(__file__).resolve().parents[2]
ACTION_DIR = ROOT / "actions/validation-gate"
ACTION_FILE = ACTION_DIR / "action.yml"
GATE = ACTION_DIR / "gate.cjs"

SHARED_WAIVE = '["plan", "test"]'
RELEASE_JOB = "release-scope"


def gate_succeeds(needs: dict[str, dict[str, str]], required: dict[str, bool | str]) -> bool:
    script = "const {validateGate}=require(process.argv[1]); validateGate(JSON.parse(process.argv[2]), JSON.parse(process.argv[3]));"
    return (
        subprocess.run(
            ["node", "-e", script, str(GATE), json.dumps(needs), json.dumps(required)], capture_output=True
        ).returncode
        == 0
    )


@pytest.mark.parametrize("required", [True, False])
@pytest.mark.parametrize("result", ["success", "failure", "cancelled", "skipped", "", "neutral"])
def test_gate_only_accepts_success_or_an_explicitly_unneeded_skip(required: bool, result: str) -> None:
    assert gate_succeeds({"lane": {"result": result}}, {"lane": required}) == (
        result == "success" or (not required and result == "skipped")
    )


@pytest.mark.parametrize(
    "needs,required",
    [({}, {"lane": True}), ({"lane": {"result": "success"}}, {}), ({"lane": {"result": "skipped"}}, {"lane": "false"})],
)
def test_gate_rejects_missing_edges_or_untyped_admission(
    needs: dict[str, dict[str, str]], required: dict[str, bool | str]
) -> None:
    assert not gate_succeeds(needs, required)


@pytest.mark.parametrize("decision", [False, True, None, "false", 0])
@pytest.mark.parametrize("planner", ["success", "failure", "skipped", "cancelled"])
def test_selected_lane_gate_requires_successful_planning_and_literal_false(decision, planner):
    needs = {"select-tests": {"result": planner}, "tests": {"result": "skipped"},
             "metadata": {"result": "success"}}
    script = """
    const {validateGate, selectedRequirements}=require(process.argv[1]);
    const needs=JSON.parse(process.argv[2]);
    validateGate(needs, selectedRequirements(needs, 'select-tests',
      {unit:JSON.parse(process.argv[3])}, {tests:['unit']}));
    """
    result = subprocess.run(["node", "-e", script, str(GATE), json.dumps(needs), json.dumps(decision)],
                            capture_output=True)
    assert (result.returncode == 0) == (planner == "success" and decision is False)


def test_selected_lane_gate_cannot_ignore_metadata_or_an_unmapped_job():
    script = """
    const {validateGate, selectedRequirements}=require(process.argv[1]);
    const needs={'select-tests':{result:'success'},tests:{result:'skipped'},metadata:{result:'skipped'}};
    validateGate(needs, selectedRequirements(needs,'select-tests',{unit:false},{tests:['unit']}));
    """
    assert subprocess.run(["node", "-e", script, str(GATE)], capture_output=True).returncode != 0


def _plain_gate(needs: dict[str, dict[str, str]], lane_jobs: str = "{}") -> subprocess.CompletedProcess:
    """The action's own default inputs: no `required`, planner `select-tests`, lanes `{}`."""
    script = """
    const {validateGate, selectedRequirements}=require(process.argv[1]);
    const needs=JSON.parse(process.argv[2]);
    validateGate(needs, selectedRequirements(needs, 'select-tests', {}, JSON.parse(process.argv[3])));
    """
    return subprocess.run(["node", "-e", script, str(GATE), json.dumps(needs), lane_jobs],
                          capture_output=True, text=True)


@pytest.mark.parametrize("result", ["success", "failure", "cancelled", "skipped", ""])
def test_plain_gate_without_planner_requires_every_need_to_succeed(result):
    needs = {"tests": {"result": "success"}, "typing": {"result": result}}
    assert (_plain_gate(needs).returncode == 0) == (result == "success")


def test_lane_mapping_still_requires_its_planner():
    run = _plain_gate({"tests": {"result": "skipped"}}, '{"tests":["unit"]}')
    assert run.returncode != 0 and "planner 'select-tests'" in run.stderr


def _run_action(needs: object, *, summary_path: Path | None = None, **inputs: str) -> dict:
    """Run the action's own github-script body with a recording `core`, as the runner would."""
    action = yaml.safe_load(ACTION_FILE.read_text(encoding="utf-8"))
    step = action["runs"]["steps"][0]
    defaults = {name: str(spec.get("default", "")) for name, spec in action["inputs"].items()}
    script = r"""
    const calls = {failed: [], info: [], outputs: {}};
    const core = {
      setFailed: m => calls.failed.push(m),
      info: m => calls.info.push(m),
      setOutput: (k, v) => { calls.outputs[k] = v; },
    };
    const AsyncFunction = Object.getPrototypeOf(async function(){}).constructor;
    new AsyncFunction('core', process.env.ACTION_SCRIPT)(core)
      .then(() => console.log(JSON.stringify(calls)), error => { console.log(JSON.stringify({thrown: String(error)})); });
    """
    env = os.environ | {
        "GITHUB_ACTION_PATH": str(ACTION_DIR),
        "ACTION_SCRIPT": step["with"]["script"],
        "GITHUB_STEP_SUMMARY": str(summary_path) if summary_path is not None else "",
        "VALIDATION_NEEDS": needs if isinstance(needs, str) else json.dumps(needs),
        "VALIDATION_REQUIRED": inputs.get("required", defaults["required"]),
        "VALIDATION_PLANNER": inputs.get("planner", defaults["planner"]),
        "VALIDATION_LANES": inputs.get("lanes", defaults["lanes"]),
        "VALIDATION_LANE_JOBS": inputs.get("lane_jobs", defaults["lane-jobs"]),
        "VALIDATION_RELEASE_JOB": inputs.get("release_job", defaults["release-job"]),
        "VALIDATION_RELEASE_ONLY": inputs.get("release_only", defaults["release-only"]),
        "VALIDATION_RELEASE_WAIVE": inputs.get("release_waive", defaults["release-waive"]),
    }
    result = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True, env=env)
    calls = json.loads(result.stdout)
    calls["summary"] = summary_path.read_text(encoding="utf-8") if summary_path and summary_path.exists() else ""
    return calls


def test_action_metadata_declares_explicit_release_waiver_interface() -> None:
    """INVARIANT: action.yml exposes the exact documented release-waiver inputs, env wiring, and output."""
    action = yaml.safe_load(ACTION_FILE.read_text(encoding="utf-8"))
    assert action["inputs"]["release-job"]["default"] == ""
    assert action["inputs"]["release-only"]["default"] == "false"
    assert action["inputs"]["release-waive"]["default"] == "[]"
    assert action["outputs"]["release-only"]["value"] == "${{ steps.gate.outputs.release-only }}"
    step = action["runs"]["steps"][0]
    assert step["id"] == "gate"
    assert step["env"]["VALIDATION_RELEASE_JOB"] == "${{ inputs.release-job }}"
    assert step["env"]["VALIDATION_RELEASE_ONLY"] == "${{ inputs.release-only }}"
    assert step["env"]["VALIDATION_RELEASE_WAIVE"] == "${{ inputs.release-waive }}"


def test_action_reports_every_failing_job_without_an_unhandled_error():
    calls = _run_action({"tests": {"result": "failure"}, "typing": {"result": "cancelled"},
                         "docs": {"result": "skipped"}, "lint": {"result": "success"}})
    assert "thrown" not in calls
    assert calls["outputs"] == {"release-only": "false"}
    assert calls["failed"] == [
        "Validation gate failed: 3 of 4 prerequisite jobs did not pass: "
        "docs was skipped but is required; tests failed; typing was cancelled."
    ]


def test_action_passes_and_names_plan_skipped_jobs(tmp_path: Path):
    summary = tmp_path / "summary.md"
    calls = _run_action(
        {"select-tests": {"result": "success"}, "unit": {"result": "skipped"}, "lint": {"result": "success"}},
        summary_path=summary,
        lanes='{"unit": false}',
        lane_jobs='{"unit": ["unit"]}',
    )
    assert calls["failed"] == []
    assert calls["outputs"] == {"release-only": "false"}
    assert calls["summary"] == ""
    assert calls["info"] == ["Validation gate passed: 2 prerequisite jobs succeeded; "
                             "skipped as not needed by the plan: unit."]


def test_action_reports_a_configuration_error_plainly():
    calls = _run_action({"unit": {"result": "skipped"}}, lane_jobs='{"unit": ["unit"]}')
    assert calls["outputs"] == {"release-only": "false"}
    assert len(calls["failed"]) == 1
    assert calls["failed"][0].startswith("Validation gate configuration error: lane-jobs needs the planner")


def test_release_waiver_accepts_verified_skipped_plan_and_test_with_truthful_summary(tmp_path: Path) -> None:
    """INVARIANT (I1, I2, I4): Successful classifier with exact 'true' waives specified skipped jobs and emits output/summary."""
    summary = tmp_path / "summary.md"
    needs = {
        RELEASE_JOB: {"result": "success"},
        "plan": {"result": "skipped"},
        "test": {"result": "skipped"},
        "metadata": {"result": "success"},
    }
    calls = _run_action(
        needs,
        summary_path=summary,
        release_job=RELEASE_JOB,
        release_only="true",
        release_waive=SHARED_WAIVE,
    )
    assert calls["failed"] == []
    assert calls["outputs"] == {"release-only": "true"}
    assert calls["info"] == [
        "Validation gate passed: 2 prerequisite jobs succeeded; "
        "waived by release-only classification (release-scope): plan, test."
    ]
    assert "### Validation gate: release-only waiver accepted" in calls["summary"]
    assert "- Classifier: `release-scope` (`success`, `release-only: true`)" in calls["summary"]
    assert "- Waived skipped jobs: `plan`, `test`" in calls["summary"]
    assert "- Succeeded prerequisites: `metadata`, `release-scope`" in calls["summary"]
    assert "do not prove test or scan execution" in calls["summary"]


@pytest.mark.parametrize(
    "release_only",
    ["false", "", "unknown", "True", "TRUE", "1", "yes", "true "],
)
def test_release_waiver_requires_exact_true_string(tmp_path: Path, release_only: str) -> None:
    """INVARIANT (I1): Any release-only value other than exact 'true' cannot waive required work."""
    summary = tmp_path / "summary.md"
    skipped_needs = {
        RELEASE_JOB: {"result": "success"},
        "plan": {"result": "skipped"},
        "test": {"result": "skipped"},
    }
    failed = _run_action(
        skipped_needs,
        summary_path=summary,
        release_job=RELEASE_JOB,
        release_only=release_only,
        release_waive=SHARED_WAIVE,
    )
    assert failed["outputs"] == {"release-only": "false"}
    assert failed["failed"] == [
        "Validation gate failed: 2 of 3 prerequisite jobs did not pass: "
        "plan was skipped but is required; test was skipped but is required."
    ]
    assert failed["summary"] == ""

    normal_needs = {
        RELEASE_JOB: {"result": "success"},
        "plan": {"result": "success"},
        "test": {"result": "success"},
    }
    passed = _run_action(
        normal_needs,
        summary_path=summary,
        release_job=RELEASE_JOB,
        release_only=release_only,
        release_waive=SHARED_WAIVE,
    )
    assert passed["failed"] == []
    assert passed["outputs"] == {"release-only": "false"}
    assert passed["summary"] == ""


@pytest.mark.parametrize("classifier_result", ["skipped", "failure", "cancelled", "", "neutral"])
def test_release_waiver_requires_classifier_result_success(tmp_path: Path, classifier_result: str) -> None:
    """INVARIANT (I1): Classifier must finish with result 'success'; skipped/failed/cancelled/missing cannot waive."""
    summary = tmp_path / "summary.md"
    needs = {
        RELEASE_JOB: {"result": classifier_result},
        "plan": {"result": "skipped"},
        "test": {"result": "skipped"},
    }
    calls = _run_action(
        needs,
        summary_path=summary,
        release_job=RELEASE_JOB,
        release_only="true",
        release_waive=SHARED_WAIVE,
    )
    assert calls["outputs"] == {"release-only": "false"}
    assert len(calls["failed"]) == 1
    assert "plan was skipped but is required" in calls["failed"][0]
    assert "test was skipped but is required" in calls["failed"][0]
    assert "### Validation gate: release-only waiver not accepted" in calls["summary"]


@pytest.mark.parametrize("bad_result", ["failure", "cancelled", "", "neutral"])
def test_release_waiver_never_waives_failed_cancelled_or_missing_jobs(tmp_path: Path, bad_result: str) -> None:
    """INVARIANT (I3): Waived jobs must be skipped or success; failed, cancelled, or missing results always fail."""
    summary = tmp_path / "summary.md"
    needs = {
        RELEASE_JOB: {"result": "success"},
        "plan": {"result": "skipped"},
        "test": {"result": bad_result},
    }
    calls = _run_action(
        needs,
        summary_path=summary,
        release_job=RELEASE_JOB,
        release_only="true",
        release_waive=SHARED_WAIVE,
    )
    assert calls["outputs"] == {"release-only": "false"}
    assert len(calls["failed"]) == 1
    assert "test" in calls["failed"][0]
    assert "### Validation gate: release-only waiver not accepted" in calls["summary"]


def test_release_waiver_never_waives_unrelated_required_jobs(tmp_path: Path) -> None:
    """INVARIANT (I2): Required jobs outside release-waive still fail if skipped."""
    summary = tmp_path / "summary.md"
    needs = {
        RELEASE_JOB: {"result": "success"},
        "plan": {"result": "skipped"},
        "test": {"result": "skipped"},
        "security": {"result": "skipped"},
    }
    calls = _run_action(
        needs,
        summary_path=summary,
        release_job=RELEASE_JOB,
        release_only="true",
        release_waive=SHARED_WAIVE,
    )
    assert calls["outputs"] == {"release-only": "false"}
    assert calls["failed"] == [
        "Validation gate failed: 1 of 4 prerequisite jobs did not pass: security was skipped but is required."
    ]
    assert "### Validation gate: release-only waiver not accepted" in calls["summary"]


def test_release_only_output_is_false_when_no_required_waived_job_was_skipped(tmp_path: Path) -> None:
    """INVARIANT (I4): If normal validation ran (or already proved a zero-work skip), output release-only stays 'false'."""
    summary = tmp_path / "summary.md"
    ran_all_needs = {
        RELEASE_JOB: {"result": "success"},
        "plan": {"result": "success"},
        "test": {"result": "success"},
    }
    calls = _run_action(
        ran_all_needs,
        summary_path=summary,
        release_job=RELEASE_JOB,
        release_only="true",
        release_waive=SHARED_WAIVE,
    )
    assert calls["failed"] == []
    assert calls["outputs"] == {"release-only": "false"}
    assert calls["summary"] == ""

    # Normal planner ran and proved unit lane false (required.tests=false): release waiver waived nothing.
    normal_lane_skip = _run_action(
        {
            RELEASE_JOB: {"result": "success"},
            "select-tests": {"result": "success"},
            "tests": {"result": "skipped"},
            "metadata": {"result": "success"},
        },
        summary_path=summary,
        planner="select-tests",
        lanes='{"unit": false}',
        lane_jobs='{"tests": ["unit"]}',
        release_job=RELEASE_JOB,
        release_only="true",
        release_waive='["select-tests", "tests"]',
    )
    assert normal_lane_skip["failed"] == []
    assert normal_lane_skip["outputs"] == {"release-only": "false"}
    assert normal_lane_skip["summary"] == ""

    # Plain gate regular PR: early classifier skipped, normal required jobs succeeded.
    plain_regular = _run_action(
        {RELEASE_JOB: {"result": "skipped"}, "plan": {"result": "success"}, "test": {"result": "success"}},
        summary_path=summary,
        release_job=RELEASE_JOB,
        release_only="",
        release_waive=SHARED_WAIVE,
    )
    assert plain_regular["failed"] == []
    assert plain_regular["outputs"] == {"release-only": "false"}
    assert plain_regular["summary"] == ""


def test_release_waiver_accepts_when_required_planner_is_waived_and_downstream_required_is_false(tmp_path: Path) -> None:
    """INVARIANT (I4): When a required planner is release-waived, already optional downstream jobs are reported separately."""
    summary = tmp_path / "summary.md"
    needs = {
        RELEASE_JOB: {"result": "success"},
        "plan": {"result": "skipped"},
        "test": {"result": "skipped"},
        "metadata": {"result": "success"},
    }
    calls = _run_action(
        needs,
        summary_path=summary,
        required=json.dumps({RELEASE_JOB: False, "plan": True, "test": False, "metadata": True}),
        release_job=RELEASE_JOB,
        release_only="true",
        release_waive=SHARED_WAIVE,
    )
    assert calls["failed"] == []
    assert calls["outputs"] == {"release-only": "true"}
    assert "- Waived skipped jobs: `plan`" in calls["summary"]
    assert "- Other not-required skipped jobs: `test`" in calls["summary"]


def test_legacy_core_without_set_output_remains_compatible() -> None:
    """INVARIANT: Direct callers passing a legacy core object without setOutput continue to work."""
    script = r"""
    const { run } = require(process.argv[1]);
    const calls = { failed: [], info: [] };
    run({ VALIDATION_NEEDS: JSON.stringify({ tests: { result: 'success' } }) }, {
      setFailed: m => calls.failed.push(m),
      info: m => calls.info.push(m),
    });
    console.log(JSON.stringify(calls));
    """
    result = subprocess.run(["node", "-e", script, str(GATE)], capture_output=True, text=True, check=True)
    assert json.loads(result.stdout) == {
        "failed": [],
        "info": ["Validation gate passed: 1 prerequisite jobs succeeded."],
    }


def test_release_waiver_summary_reports_only_actually_skipped_waived_jobs(tmp_path: Path) -> None:
    """INVARIANT (I4): Summary lists only actually skipped waived jobs separately from succeeded and other-skipped jobs."""
    summary = tmp_path / "summary.md"
    needs = {
        RELEASE_JOB: {"result": "success"},
        "plan": {"result": "skipped"},
        "test": {"result": "success"},
        "optional-check": {"result": "skipped"},
    }
    calls = _run_action(
        needs,
        summary_path=summary,
        required=json.dumps({RELEASE_JOB: False, "plan": True, "test": True, "optional-check": False}),
        release_job=RELEASE_JOB,
        release_only="true",
        release_waive=SHARED_WAIVE,
    )
    assert calls["failed"] == []
    assert calls["outputs"] == {"release-only": "true"}
    assert "- Waived skipped jobs: `plan`" in calls["summary"]
    assert "- Succeeded prerequisites: `release-scope`, `test`" in calls["summary"]
    assert "- Other not-required skipped jobs: `optional-check`" in calls["summary"]


def test_release_waiver_works_with_explicit_required_map_and_never_waives_required_classifier(tmp_path: Path) -> None:
    """INVARIANT (I2): Explicit required map works for release and regular PRs, and honors required[release-job]=true."""
    summary = tmp_path / "summary.md"
    regular_needs = {
        RELEASE_JOB: {"result": "skipped"},
        "plan": {"result": "success"},
        "test": {"result": "success"},
        "security": {"result": "success"},
    }
    regular = _run_action(
        regular_needs,
        summary_path=summary,
        required=json.dumps({RELEASE_JOB: False, "plan": True, "test": True, "security": True}),
        release_job=RELEASE_JOB,
        release_only="",
        release_waive=SHARED_WAIVE,
    )
    assert regular["failed"] == []
    assert regular["outputs"] == {"release-only": "false"}
    assert regular["summary"] == ""

    # When caller explicitly marks release-job as required=true (e.g. candidate PR), skipping it must fail.
    skipped_required_classifier = _run_action(
        regular_needs,
        summary_path=summary,
        required=json.dumps({RELEASE_JOB: True, "plan": True, "test": True, "security": True}),
        release_job=RELEASE_JOB,
        release_only="true",
        release_waive=SHARED_WAIVE,
    )
    assert skipped_required_classifier["outputs"] == {"release-only": "false"}
    assert skipped_required_classifier["failed"] == [
        "Validation gate failed: 1 of 4 prerequisite jobs did not pass: release-scope was skipped but is required."
    ]


def test_release_waiver_works_with_lane_jobs_for_both_release_and_regular_prs(tmp_path: Path) -> None:
    """INVARIANT: lane-jobs mode accepts release waivers, passes regular PRs with skipped early classifier, and enforces unwaived jobs."""
    release_summary = tmp_path / "release.md"
    release_needs = {
        RELEASE_JOB: {"result": "success"},
        "select-tests": {"result": "skipped"},
        "tests": {"result": "skipped"},
        "metadata": {"result": "success"},
    }
    waived = _run_action(
        release_needs,
        summary_path=release_summary,
        planner="select-tests",
        lanes="{}",
        lane_jobs='{"tests": ["unit"]}',
        release_job=RELEASE_JOB,
        release_only="true",
        release_waive='["select-tests", "tests"]',
    )
    assert waived["failed"] == []
    assert waived["outputs"] == {"release-only": "true"}
    assert "- Waived skipped jobs: `select-tests`, `tests`" in waived["summary"]

    # Omitting tests from release-waive must fail because select-tests did not succeed to produce lanes.
    unwaived_lane = _run_action(
        release_needs,
        planner="select-tests",
        lanes="{}",
        lane_jobs='{"tests": ["unit"]}',
        release_job=RELEASE_JOB,
        release_only="true",
        release_waive='["select-tests"]',
    )
    assert unwaived_lane["outputs"] == {"release-only": "false"}
    assert unwaived_lane["failed"] == [
        "Validation gate failed: 1 of 4 prerequisite jobs did not pass: tests was skipped but is required."
    ]

    # Regular PR: early classifier skips at scheduler level; normal lane selection passes with release-only='false'.
    regular_summary = tmp_path / "regular.md"
    regular_needs = {
        RELEASE_JOB: {"result": "skipped"},
        "select-tests": {"result": "success"},
        "tests": {"result": "skipped"},
        "metadata": {"result": "success"},
    }
    regular = _run_action(
        regular_needs,
        summary_path=regular_summary,
        planner="select-tests",
        lanes='{"unit": false}',
        lane_jobs='{"tests": ["unit"]}',
        release_job=RELEASE_JOB,
        release_only="",
        release_waive='["select-tests", "tests"]',
    )
    assert regular["failed"] == []
    assert regular["outputs"] == {"release-only": "false"}
    assert regular["summary"] == ""

    # Classifier inside the planner itself: accepted when planner succeeds with release-only='true',
    # and mandatory (cannot be skipped) when planner is skipped.
    planner_as_classifier_accepted = _run_action(
        {"select-tests": {"result": "success"}, "tests": {"result": "skipped"}},
        summary_path=tmp_path / "planner-classifier.md",
        planner="select-tests",
        lanes="{}",
        lane_jobs='{"tests": ["unit"]}',
        release_job="select-tests",
        release_only="true",
        release_waive='["tests"]',
    )
    assert planner_as_classifier_accepted["failed"] == []
    assert planner_as_classifier_accepted["outputs"] == {"release-only": "true"}
    assert "- Waived skipped jobs: `tests`" in planner_as_classifier_accepted["summary"]

    planner_as_classifier_skipped = _run_action(
        {"select-tests": {"result": "skipped"}, "tests": {"result": "success"}},
        planner="select-tests",
        lanes="{}",
        lane_jobs='{"tests": ["unit"]}',
        release_job="select-tests",
        release_only="false",
        release_waive='["tests"]',
    )
    assert planner_as_classifier_skipped["outputs"] == {"release-only": "false"}
    assert planner_as_classifier_skipped["failed"] == [
        "Validation gate failed: 1 of 2 prerequisite jobs did not pass: select-tests was skipped but is required."
    ]


@pytest.mark.parametrize(
    ("needs", "inputs", "expected_fragment"),
    [
        pytest.param(
            {"plan": {"result": "success"}},
            {"release_only": "true"},
            "release-only requires release-job and release-waive",
            id="release-only-true-without-config",
        ),
        pytest.param(
            {"plan": {"result": "success"}},
            {"release_only": "unknown"},
            "release-only requires release-job and release-waive",
            id="release-only-unknown-without-config",
        ),
        pytest.param(
            {"plan": {"result": "skipped"}},
            {"release_waive": '["plan"]'},
            "release-waive requires release-job",
            id="waive-without-release-job",
        ),
        pytest.param(
            {RELEASE_JOB: {"result": "success"}, "plan": {"result": "success"}},
            {"release_job": RELEASE_JOB, "release_waive": "[]"},
            "release-job requires a non-empty release-waive",
            id="release-job-with-empty-waive",
        ),
        pytest.param(
            {"plan": {"result": "success"}},
            {"release_job": RELEASE_JOB, "release_only": "false", "release_waive": '["plan"]'},
            "release-job 'release-scope' must be a direct prerequisite in needs",
            id="missing-release-job-even-when-false",
        ),
        pytest.param(
            {RELEASE_JOB: {"result": "success"}, "plan": {"result": "skipped"}},
            {"release_job": RELEASE_JOB, "release_only": "true", "release_waive": f'["{RELEASE_JOB}", "plan"]'},
            "release-waive cannot include release-job 'release-scope'",
            id="waive-includes-classifier",
        ),
        pytest.param(
            {RELEASE_JOB: {"result": "success"}, "plan": {"result": "skipped"}},
            {"release_job": RELEASE_JOB, "release_only": "true", "release_waive": '["plan", "missing-job"]'},
            "release-waive references jobs not in needs: missing-job",
            id="waive-missing-job",
        ),
        pytest.param(
            {RELEASE_JOB: {"result": "success"}, "plan": {"result": "skipped"}},
            {"release_job": RELEASE_JOB, "release_only": "true", "release_waive": '["plan", "plan"]'},
            "duplicate job IDs",
            id="waive-duplicates",
        ),
        pytest.param(
            {RELEASE_JOB: {"result": "success"}, "plan": {"result": "skipped"}},
            {"release_job": RELEASE_JOB, "release_waive": '{"plan": true}'},
            "release-waive must be a JSON array",
            id="waive-object",
        ),
        pytest.param(
            {RELEASE_JOB: {"result": "success"}, "plan": {"result": "skipped"}},
            {"release_job": RELEASE_JOB, "release_waive": '[""]'},
            "non-empty job ID strings",
            id="waive-empty-entry",
        ),
        pytest.param(
            {RELEASE_JOB: {"result": "success"}, "plan": {"result": "skipped"}},
            {"release_job": f" {RELEASE_JOB} ", "release_waive": '["plan"]'},
            "leading or trailing whitespace",
            id="release-job-whitespace",
        ),
        pytest.param(
            {"plan": {"result": "success"}},
            {"release_job": "toString", "release_waive": '["plan"]'},
            "release-job 'toString' must be a direct prerequisite in needs",
            id="prototype-release-job",
        ),
        pytest.param(
            {RELEASE_JOB: {"result": "success"}, "plan": {"result": "success"}},
            {"release_job": RELEASE_JOB, "release_waive": '["constructor"]'},
            "release-waive references jobs not in needs: constructor",
            id="prototype-waive-job",
        ),
        pytest.param(
            {RELEASE_JOB: {"result": "success"}, "tests": {"result": "success"}},
            {
                "required": json.dumps({RELEASE_JOB: True, "tests": True}),
                "lane_jobs": '{"tests": ["unit"]}',
                "release_job": RELEASE_JOB,
                "release_waive": '["tests"]',
            },
            "Cannot combine required with lane-jobs",
            id="combine-required-and-lane-jobs",
        ),
        pytest.param(
            {RELEASE_JOB: {"result": "success"}, "select-tests": {"result": "success"}, "tests": {"result": "success"}},
            {
                "planner": "select-tests",
                "lanes": '{"unit": false}',
                "lane_jobs": f'{{"{RELEASE_JOB}": ["unit"]}}',
                "release_job": RELEASE_JOB,
                "release_waive": '["tests"]',
            },
            "lane-jobs cannot map release-job 'release-scope'",
            id="lane-jobs-maps-release-job",
        ),
        pytest.param(
            "[]",
            {},
            "needs must be a JSON object",
            id="needs-not-object",
        ),
    ],
)
def test_unsafe_release_waiver_configurations_fail_closed(
    needs: object, inputs: dict[str, str], expected_fragment: str
) -> None:
    """INVARIANT: Unsafe or malformed gate configurations fail closed with a configuration error and release-only='false'."""
    calls = _run_action(needs, **inputs)
    assert calls["outputs"] == {"release-only": "false"}
    assert len(calls["failed"]) == 1
    assert calls["failed"][0].startswith("Validation gate configuration error:")
    assert expected_fragment in calls["failed"][0]


def _run_producer_to_gate(
    repo: Path,
    *,
    profile: str,
    sha: str,
    attempt: str,
    context: dict,
    live: dict,
    summary_path: Path,
    plan_result: str = "skipped",
    test_result: str = "skipped",
    metadata_result: str = "success",
    release_waive: str = SHARED_WAIVE,
) -> tuple[dict[str, str], dict]:
    """Execute real actions/release-scope and feed its exact output into real actions/validation-gate."""
    producer_outputs = release_scope_tests._run_action(
        repo,
        profile=profile,
        branch=release_scope_tests.RELEASE_BRANCH,
        sha=sha,
        attempt=attempt,
        context=context,
        live=live,
    )
    needs = {
        RELEASE_JOB: {"result": "success"},
        "plan": {"result": plan_result},
        "test": {"result": test_result},
        "metadata": {"result": metadata_result},
    }
    gate_calls = _run_action(
        needs,
        summary_path=summary_path,
        required=json.dumps({RELEASE_JOB: False, "plan": True, "test": True, "metadata": True}),
        release_job=RELEASE_JOB,
        release_only=producer_outputs["release-only"],
        release_waive=release_waive,
    )
    return producer_outputs, gate_calls


@pytest.mark.parametrize("profile", ["python", "services"])
def test_real_release_scope_to_validation_gate_shared_positive_case(tmp_path: Path, profile: str) -> None:
    """Shared end-to-end case: real release-scope verifies first-attempt metadata and validation-gate waives skipped plan/test."""
    repo = tmp_path / "repo"
    if profile == "python":
        base, pr_head, merge_sha = release_scope_tests._make_python_release_repo(repo)
    else:
        base, pr_head, merge_sha = release_scope_tests._make_services_release_repo(repo)
    context, live = release_scope_tests._valid_fixture(base, pr_head, merge_sha)
    summary = tmp_path / "summary.md"

    producer_outputs, gate_calls = _run_producer_to_gate(
        repo,
        profile=profile,
        sha=merge_sha,
        attempt="1",
        context=context,
        live=live,
        summary_path=summary,
    )
    assert producer_outputs["release-only"] == "true"
    assert gate_calls["failed"] == []
    assert gate_calls["outputs"] == {"release-only": "true"}
    assert "- Waived skipped jobs: `plan`, `test`" in gate_calls["summary"]


@pytest.mark.parametrize(
    ("control", "expected_producer", "expected_failure"),
    [
        ("extra-code-change", "false", "plan was skipped but is required; test was skipped but is required"),
        ("api-proof-failed", "false", "plan was skipped but is required; test was skipped but is required"),
        ("stale-base-tip", "false", "plan was skipped but is required; test was skipped but is required"),
        ("rerun-attempt", "false", "plan was skipped but is required; test was skipped but is required"),
        ("failed-test-job", "true", "test failed"),
        ("failed-metadata-job", "true", "metadata failed"),
        ("missing-waive-job", "true", "Validation gate configuration error: release-waive references jobs not in needs: nonexistent"),
    ],
)
def test_real_release_scope_to_validation_gate_negative_controls_block_bypass(
    tmp_path: Path, control: str, expected_producer: str, expected_failure: str
) -> None:
    """Negative controls: failed proof, stale base, reruns, code edits, missing jobs, or failed checks cannot bypass required work."""
    repo = tmp_path / "repo"
    base, pr_head, merge_sha = release_scope_tests._make_python_release_repo(
        repo, extra_change=(control == "extra-code-change")
    )
    context, live = release_scope_tests._valid_fixture(base, pr_head, merge_sha)
    attempt = "1"
    test_result = "skipped"
    metadata_result = "success"
    release_waive = SHARED_WAIVE

    if control == "api-proof-failed":
        live["apiError"] = "pulls.get"
    elif control == "stale-base-tip":
        live["branch"]["commit"]["sha"] = "f" * 40
    elif control == "rerun-attempt":
        attempt = "2"
    elif control == "failed-test-job":
        test_result = "failure"
    elif control == "failed-metadata-job":
        metadata_result = "failure"
    elif control == "missing-waive-job":
        release_waive = '["plan", "test", "nonexistent"]'

    summary = tmp_path / "summary.md"
    producer_outputs, gate_calls = _run_producer_to_gate(
        repo,
        profile="python",
        sha=merge_sha,
        attempt=attempt,
        context=context,
        live=live,
        summary_path=summary,
        test_result=test_result,
        metadata_result=metadata_result,
        release_waive=release_waive,
    )
    assert producer_outputs["release-only"] == expected_producer
    assert gate_calls["outputs"] == {"release-only": "false"}
    assert len(gate_calls["failed"]) == 1
    assert expected_failure in gate_calls["failed"][0]


def test_existing_explicit_requirements_still_take_precedence_without_release_waivers() -> None:
    calls = _run_action(
        {"plan": {"result": "success"}, "tests": {"result": "skipped"}},
        required='{"plan":true,"tests":false}',
        lane_jobs='{"tests":["unit"]}',
    )
    assert calls["failed"] == []
    assert calls["outputs"]["release-only"] == "false"
