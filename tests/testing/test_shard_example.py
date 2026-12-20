"""Run the documented example through real planning, pytest and completion checks."""

import fnmatch
import os
import re
import subprocess
import sys
from pathlib import Path
from xml.etree import ElementTree

import pytest
import yaml

from ci_esta.testing.gha_expressions import Context, evaluate, evaluate_value

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / "examples/pytest-shards/run_shard.py"
VERIFIER = ROOT / "src/ci_esta/testing/evidence_scripts/verify.sh"


@pytest.mark.parametrize("shards", [1, 4])
def test_example_preserves_every_test_and_rejects_missing_evidence(tmp_path, shards):
    tests = tmp_path / "tests"
    tests.mkdir()
    for index in range(4):
        (tests / f"test_case_{index}.py").write_text(
            "import os\n"
            "def test_passes():\n"
            "    if cpus := os.environ.get('CI_ESTA_SHARD_CPU'):\n"
            "        assert os.sched_getaffinity(0) == set(map(int, cpus.split(',')))\n"
        )
    (tmp_path / ".test_durations").write_text("{}")
    cli = [sys.executable, "-m", "ci_esta.testing.cli"]
    subprocess.run(
        [*cli, "plan", "--test-root", "tests", "--shards", str(shards), "--exact-files", "--output-dir", "splits"],
        cwd=tmp_path,
        check=True,
    )
    subprocess.run(
        [*cli, "run-local", "--shards", str(shards), "--log-dir", "logs", "--", sys.executable, str(RUNNER)],
        cwd=tmp_path,
        check=True,
    )
    cases = [
        case.attrib["classname"]
        for path in tmp_path.glob("junit-group-*.xml")
        for case in ElementTree.parse(path).getroot().iter("testcase")
    ]
    assert sorted(cases) == [f"tests.test_case_{index}" for index in range(4)]
    env = {**os.environ, "PLAN_SHARD_COUNT": str(shards), "PLAN_MODE": "full"}
    subprocess.run(["bash", str(VERIFIER)], cwd=tmp_path, env=env, check=True)
    (tmp_path / "pytest-status-group-1").unlink()
    assert subprocess.run(["bash", str(VERIFIER)], cwd=tmp_path, env=env).returncode != 0


def test_example_retains_test_failure_and_does_not_run_empty_shards(tmp_path):
    (tmp_path / "splits").mkdir()
    (tmp_path / "test_failure.py").write_text("def test_fails(): assert False\n")
    plan = tmp_path / "splits/group-1.txt"
    plan.write_text("test_failure.py\n")
    env = {**os.environ, "GV_PYTEST_SHARD_INDEX": "1"}
    assert subprocess.run([sys.executable, str(RUNNER)], cwd=tmp_path, env=env).returncode == 1
    assert (tmp_path / "pytest-status-group-1").read_text().strip() == "1"
    plan.write_text("")
    result = subprocess.run([sys.executable, str(RUNNER)], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert result.returncode != 0
    assert "Empty assigned shard" in result.stderr


# gv:test-dependency: examples/pytest-shards/workflow.yml
def test_partial_rerun_collects_only_the_pools_of_its_plan():
    jobs = yaml.safe_load((RUNNER.parent / "workflow.yml").read_text())["jobs"]

    def action(job, name):
        return next(step for step in jobs[job]["steps"] if f"/{name}@" in step.get("uses", ""))

    def render(template, context):
        return re.sub(r"\$\{\{(.*?)\}\}", lambda match: str(evaluate_value(match[1], context)), template)

    plan = action("plan", "upload-artifact")
    context: Context = {"github": {"run_attempt": "1"}, "steps": {plan["id"]: {"outputs": {"artifact-id": "123"}}}}
    attempt = evaluate_value(jobs["plan"]["outputs"]["attempt"], context)
    assert attempt == "1"
    plan_name = render(plan["with"]["name"], context)
    context["needs"] = {"plan": {"outputs": {"attempt": attempt}}}
    pool = action("tests", "upload-artifact")["with"]
    layout = action("gate", "download-artifact")["with"]["pattern"]
    learn = action("gate", "learn-test-timings")["if"]

    context["matrix"] = {"pool": {"id": "a"}}
    retained = render(pool["name"], context)
    context["matrix"]["pool"]["id"] = "b"
    original = render(pool["name"], context)
    assert evaluate(learn, context)
    context["github"]["run_attempt"] = "2"
    assert render(action("tests", "download-artifact")["with"]["name"], context) == plan_name
    assert render(pool["name"], context) == original and pool["overwrite"] is True
    assert original != retained
    assert all(fnmatch.fnmatchcase(name, render(layout, context)) for name in (original, retained))
    assert not evaluate(learn, context)

    context["needs"]["plan"]["outputs"]["attempt"] = "2"
    assert not any(fnmatch.fnmatchcase(name, render(layout, context)) for name in (original, retained))
    assert evaluate(learn, context)
