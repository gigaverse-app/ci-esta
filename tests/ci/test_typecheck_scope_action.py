"""The typecheck-scope action: a scoped check needs a proven-clean base, and every doubt is the full check."""

# gv:test-dependency: .github/workflows/public-actions.yml
# gv:test-dependency: actions/typecheck-scope/action.yml
# gv:test-dependency: actions/typecheck-scope/proof.cjs
# gv:test-dependency: actions/typecheck-scope/scope.sh

import json
import os
import shutil
import subprocess
from contextlib import closing
from pathlib import Path

import pytest
import yaml
from pytest_selective.impact_graph import GraphCache
from pytest_selective.impact_models import ImpactConfig
from pytest_selective.typecheck_scope import scope as compute_typecheck_scope

from ci_esta.testing.gha_expressions import Context, evaluate, evaluate_value
from tests.testing.git_repo import commit, git, merge_pr, write

ROOT = Path(__file__).resolve().parents[2]
ACTION = ROOT / "actions/typecheck-scope"
PUBLIC_ACTIONS_WORKFLOW = ROOT / ".github/workflows/public-actions.yml"
BASE = "b" * 40


def test_action_owns_toolchain_before_scope_computation() -> None:
    steps = yaml.safe_load((ACTION / "action.yml").read_text())["runs"]["steps"]
    setup = next(step for step in steps if step.get("uses", "").startswith("astral-sh/setup-uv@"))
    scope = next(step for step in steps if step.get("id") == "scope")
    assert steps.index(setup) < steps.index(scope)
    assert setup["if"] == "steps.base.outputs.proven == 'true' && steps.caller-uv.outputs.available != 'true'"
    # A tool download failure must retain the script's conservative full check.
    assert setup["continue-on-error"] is True
    assert setup["with"]["enable-cache"] is False


def proven(check_runs: list[dict[str, str]], names: list[str]) -> bool:
    script = "const {provenClean}=require(process.argv[1]); console.log(JSON.stringify(provenClean(JSON.parse(process.argv[2]), JSON.parse(process.argv[3]))));"
    result = subprocess.run(
        ["node", "-e", script, str(ACTION / "proof.cjs"), json.dumps(check_runs), json.dumps(names)],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(result.stdout)


def run(name: str, conclusion: str, at: str = "2026-09-24T10:00:00Z", status: str = "completed") -> dict[str, str]:
    return {"name": name, "conclusion": conclusion, "status": status, "completed_at": at}


@pytest.mark.parametrize(
    ("runs", "expected"),
    [
        ([run("basedpyright", "success")], True),
        ([run("type-check / basedpyright", "success")], True),
        ([run("basedpyright", "failure")], False),
        ([run("basedpyright", "skipped")], False),
        ([run("basedpyright", "success", status="in_progress")], False),
        ([run("unit tests", "success")], False),
        ([], False),
        # A later failed rerun of the same check revokes the earlier success.
        (
            [
                run("basedpyright", "success", "2026-09-24T10:00:00Z"),
                run("basedpyright", "failure", "2026-09-24T11:00:00Z"),
            ],
            False,
        ),
        (
            [
                run("basedpyright", "failure", "2026-09-24T10:00:00Z"),
                run("basedpyright", "success", "2026-09-24T11:00:00Z"),
            ],
            True,
        ),
    ],
    ids=["success", "reusable-name", "failure", "skipped", "running", "other-check", "none", "revoked", "fixed"],
)
def test_only_a_newest_successful_checker_run_proves_the_base_clean(runs: list[dict[str, str]], expected: bool) -> None:
    """INVARIANT: a scoped check assumes a clean base, so only that checker's own success on it proves one."""
    assert proven(runs, ["basedpyright", "type-check / basedpyright"]) is expected


def execute(tmp_path: Path, *, proven_base: str, git_ok: bool, uv: str) -> dict[str, str]:
    """Run scope.sh with git and uv stubbed at the process boundary; return its GitHub outputs."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "git").write_text(f"#!/bin/bash\nexit {0 if git_ok else 1}\n")
    (bin_dir / "uv").write_text(f"#!/bin/bash\n{uv}\n")
    for tool in bin_dir.iterdir():
        tool.chmod(0o755)
    output = tmp_path / "github-output"
    output.write_text("")
    bash = shutil.which("bash")
    assert bash is not None
    subprocess.run(
        [bash, str(ACTION / "scope.sh")],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "GITHUB_OUTPUT": str(output),
            "SCOPE_PROVEN": proven_base,
            "SCOPE_CONFIG": "impact.json",
            "SCOPE_BASE": BASE,
            "SCOPE_HEAD": "HEAD",
            "SCOPE_CHECKER_CONFIG": "pyrightconfig.json",
            "SCOPE_GLOBAL_INPUTS": "uv.lock *.pyi",
            "SCOPE_MAX_FRACTION": "0.6",
            "SHARED_ACTION_PATH": str(ACTION),
        },
    )
    text = output.read_text()
    outputs: dict[str, str] = {}
    lines = iter(text.splitlines())
    for line in lines:
        if "<<" in line and "=" not in line.split("<<", 1)[0]:
            key, delimiter = line.split("<<", 1)
            outputs[key] = "\n".join(iter(lambda: next(lines), delimiter))
        elif "=" in line:
            key, value = line.split("=", 1)
            outputs[key] = value
    return outputs


SCOPED = 'printf "mode=scoped\\nfiles=2\\nreason=2 of 9\\n" > typecheck-scope.env; printf "a.py\\nb.py\\n" > typecheck-scope.txt'


@pytest.mark.parametrize(
    ("proven_base", "git_ok", "uv", "reason"),
    [
        ("false", True, SCOPED, "no successful clean-base check run"),
        ("true", False, SCOPED, "could not fetch base"),
        ("true", True, "exit 1", "scope computation failed"),
        ("true", True, "exit 0", "wrote no result"),
        (
            "true",
            True,
            'printf "mode=full\\nfiles=0\\nreason=global inputs changed: uv.lock\\n" > typecheck-scope.env',
            "uv.lock",
        ),
    ],
    ids=["unproven-base", "fetch-failed", "cli-failed", "no-result", "cli-full"],
)
def test_every_doubt_is_the_full_check(tmp_path: Path, proven_base: str, git_ok: bool, uv: str, reason: str) -> None:
    outputs = execute(tmp_path, proven_base=proven_base, git_ok=git_ok, uv=uv)
    assert outputs["mode"] == "full"
    assert reason in outputs["reason"]
    assert outputs["paths"] == ""


def test_a_proven_scope_is_handed_to_the_checker(tmp_path: Path) -> None:
    outputs = execute(tmp_path, proven_base="true", git_ok=True, uv=SCOPED)
    assert outputs["mode"] == "scoped"
    assert outputs["paths"].split() == ["a.py", "b.py"]


def test_check_names_with_spaces_survive_the_input() -> None:
    """A whitespace split turned `type-check / basedpyright` into three names that match nothing."""
    script = "const {checkNames}=require(process.argv[1]); console.log(JSON.stringify(checkNames(process.argv[2])));"
    text = "basedpyright\n  type-check / basedpyright  \n\n"
    result = subprocess.run(
        ["node", "-e", script, str(ACTION / "proof.cjs"), text], check=True, capture_output=True, text=True
    )
    assert json.loads(result.stdout) == ["basedpyright", "type-check / basedpyright"]

@pytest.mark.parametrize("event", ["push", "pull_request", "workflow_dispatch"])
def test_smoke_proves_the_completed_prerequisite_on_the_checked_sha(event: str) -> None:
    """The previous commit's gate can still be running when this smoke starts."""
    jobs = yaml.safe_load(PUBLIC_ACTIONS_WORKFLOW.read_text())["jobs"]
    smoke = jobs["cold-typecheck-scope"]
    prerequisite = smoke["needs"]
    assert prerequisite == "select-tests"
    check = jobs[prerequisite].get("name", prerequisite)
    steps = smoke["steps"]
    action = next(step for step in steps if step.get("uses") == "./actions/typecheck-scope")
    inputs = action["with"]
    sha, head = "a" * 40, "c" * 40
    payload = {
        "push": {"before": BASE},
        "pull_request": {"pull_request": {"base": {"sha": BASE}, "head": {"sha": head}}},
        "workflow_dispatch": {},
    }
    context: Context = {"github": {"event_name": event, "sha": sha, "event": payload[event]}}
    # A PR's checks belong to its head, not the synthetic merge commit.
    checked = head if event == "pull_request" else sha
    assert evaluate_value(inputs["base"], context) == evaluate_value(inputs["head"], context) == checked
    names = inputs["clean-base-checks"].splitlines()
    assert proven([run(check, "success")], names)
    assert not proven([run("Validation gate", "success")], names)

    # A different run on the same SHA must not hide a failure of our own planner.
    guard = next(step for step in steps if "needs.select-tests.result" in step.get("if", ""))
    for result in ("success", "failure", "skipped"):
        ctx: Context = {"cancelled": False, "needs": {prerequisite: {"result": result}}}
        assert evaluate(guard["if"], ctx) is (result != "success")
    assert guard["run"] == "exit 1"


def test_smoke_can_fetch_pr_head_from_a_shallow_merge_checkout(tmp_path: Path) -> None:
    origin, clone = tmp_path / "origin", tmp_path / "clone"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    for module in ("mod", "other", "third"):
        write(origin, f"src/pkg/{module}.py", "value = 1")
    write(origin, "src/pkg/__init__.py")
    write(origin, "cold-pyright.json", json.dumps({"include": ["src"]}))
    base = commit(origin)
    head, merge = merge_pr(
        origin, base=base, head_branch="feature", message="change module",
        mutate=lambda: write(origin, "src/pkg/mod.py", "value = 2"),
    )
    git(origin, "update-ref", "refs/pull/1/head", head)
    git(origin, "branch", "-d", "feature")
    git(tmp_path, "clone", "-q", "--depth=1", origin.as_uri(), str(clone))
    assert git(clone, "rev-parse", "HEAD") == merge
    config = ImpactConfig(module_roots=["src"], test_roots=[])
    with closing(GraphCache(tmp_path / "graph.sqlite3")) as cache:
        for start, mode, files in [(head, "none", []), (base, "scoped", ["src/pkg/mod.py"])]:
            git(clone, "fetch", "--no-tags", "--depth=1", "-q", "origin", start)
            result = compute_typecheck_scope(
                clone, start, head, config, cache, "cold-pyright.json", ["pyproject.toml", "uv.lock"], 0.6
            )
            assert result.mode == mode
            assert result.files == files
