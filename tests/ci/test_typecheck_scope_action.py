"""The typecheck-scope action: a scoped check needs a proven-clean base, and every doubt is the full check."""

# gv:test-dependency: .github/workflows/public-actions.yml
# gv:test-dependency: actions/typecheck-scope/action.yml
# gv:test-dependency: actions/typecheck-scope/proof.cjs
# gv:test-dependency: actions/typecheck-scope/scope.sh

import json
import os
import re
import shutil
import subprocess
from contextlib import closing
from pathlib import Path

import pytest
import yaml
from pydantic import BaseModel
from pytest_selective.impact_graph import GraphCache
from pytest_selective.impact_models import ImpactConfig
from pytest_selective.typecheck_scope import scope as compute_typecheck_scope

from ci_esta.testing.gha_expressions import Context, evaluate, evaluate_value
from tests.testing.git_repo import commit, write

ROOT = Path(__file__).resolve().parents[2]
ACTION = ROOT / "actions/typecheck-scope"
PUBLIC_ACTIONS_WORKFLOW = ROOT / ".github/workflows/public-actions.yml"
STRICT_FAKE = ROOT / "tests/ci/github_rest_fake.cjs"
BASE = "b" * 40
PREV_MAIN_SHA = "e2d937b815bdb205021836135d6bb27c690c71b4"
PUSH_HEAD_SHA = "99571a539f45b430cb566e90a902708634647db9"
PR_BASE_SHA = "f17516cb8da10470ea26b036367658f6cdffe23a"
PR_HEAD_SHA = "291e71be2bf4b364bf632994f361a90e13a3ed5c"
PR_MERGE_SHA = "1" * 40
DISPATCH_SHA = "2" * 40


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


def execute(
    tmp_path: Path,
    *,
    proven_base: str,
    git_ok: bool,
    uv: str,
    base: str = BASE,
    head: str = "HEAD",
    git_script: str | None = None,
) -> dict[str, str]:
    """Run scope.sh with git and uv stubbed at the process boundary; return its GitHub outputs."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    git_body = git_script if git_script is not None else f"exit {0 if git_ok else 1}"
    (bin_dir / "git").write_text(f"#!/bin/bash\n{git_body}\n")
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
            "SCOPE_BASE": base,
            "SCOPE_HEAD": head,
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


class ColdTypecheckSmokeConfig(BaseModel):
    jobs: dict[str, dict[str, object]]
    job: dict[str, object]
    scope_step: dict[str, object]


class ProofStepResult(BaseModel):
    outputs: dict[str, str]
    warnings: list[str]
    queried_refs: list[str]


def _cold_typecheck_smoke_config() -> ColdTypecheckSmokeConfig:
    workflow = yaml.safe_load(PUBLIC_ACTIONS_WORKFLOW.read_text(encoding="utf-8"))
    jobs = workflow["jobs"]
    job = jobs["cold-typecheck-scope"]
    step = next(item for item in job["steps"] if item.get("uses") == "./actions/typecheck-scope")
    return ColdTypecheckSmokeConfig(jobs=jobs, job=job, scope_step=step)


def _resolve_input(raw: str, context: Context) -> str:
    if "${{" in raw:
        value = evaluate_value(raw, context)
        return "" if value is None else str(value)
    return raw


def _run_action_proof_step(
    *,
    clean_base: str,
    clean_base_checks: str,
    checks_by_ref: dict[str, list[dict[str, str]]],
    api_error: str | None = None,
) -> ProofStepResult:
    """Run the actual `actions/typecheck-scope` proof github-script step against the strict REST fake."""
    action = yaml.safe_load((ACTION / "action.yml").read_text(encoding="utf-8"))
    proof_step = next(step for step in action["runs"]["steps"] if step.get("id") == "base")
    driver = r"""
const fs = require("node:fs");
const { strictGithub } = require(process.argv[1]);
const scriptSource = process.argv[2];
const checksByRef = JSON.parse(process.argv[3]);
const apiError = process.argv[4] || null;
const outputs = {};
const warnings = [];
const queried_refs = [];
const github = strictGithub({
  checks: {
    listForRef: async ({ owner, repo, ref }) => {
      if (owner !== "gigaverse-app" || repo !== "ci-esta") {
        throw new Error(`unexpected repo ${owner}/${repo}`);
      }
      queried_refs.push(ref);
      if (apiError) throw new Error(apiError);
      return { data: { check_runs: checksByRef[ref] || [] } };
    },
  },
});
const core = {
  setOutput: (name, value) => { outputs[name] = String(value); },
  warning: (message) => { warnings.push(String(message)); },
};
const context = { repo: { owner: "gigaverse-app", repo: "ci-esta" } };
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
(async () => {
  await new AsyncFunction("github", "context", "core", scriptSource)(github, context, core);
  fs.writeSync(1, JSON.stringify({ outputs, warnings, queried_refs }));
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    result = subprocess.run(
        [
            "node",
            "-e",
            driver,
            str(STRICT_FAKE),
            proof_step["with"]["script"],
            json.dumps(checks_by_ref),
            api_error or "",
        ],
        check=True,
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "GITHUB_ACTION_PATH": str(ACTION),
            "CLEAN_BASE": clean_base,
            "CLEAN_BASE_CHECKS": clean_base_checks,
        },
    )
    return ProofStepResult.model_validate_json(result.stdout)


NONE_SCOPE = 'printf "%s\\n" "$@" > uv-args.txt; printf "mode=none\\nfiles=0\\nreason=no checked file reaches a change\\n" > typecheck-scope.env; : > typecheck-scope.txt'


@pytest.mark.parametrize(
    ("context", "expected_sha", "checks_by_ref"),
    [
        (
            {
                "github": {
                    "event_name": "push",
                    "sha": PUSH_HEAD_SHA,
                    "event": {"before": PREV_MAIN_SHA},
                }
            },
            PUSH_HEAD_SHA,
            {
                # Exact run 50834110557 / e2d937b race: previous main commit's Validation gate is still running.
                PREV_MAIN_SHA: [run("Validation gate", "success", status="in_progress")],
                PUSH_HEAD_SHA: [
                    run("select-tests", "success"),
                    run("Validation gate", "success", status="in_progress"),
                ],
            },
        ),
        (
            {
                "github": {
                    "event_name": "pull_request",
                    "sha": PR_MERGE_SHA,
                    "event": {
                        "pull_request": {
                            "base": {"sha": PR_BASE_SHA},
                            "head": {"sha": PR_HEAD_SHA},
                        }
                    },
                }
            },
            PR_HEAD_SHA,
            {
                # Exact PR #365 / f17516c race: base Validation gate still running, synthetic merge SHA has no checks.
                PR_BASE_SHA: [run("Validation gate", "success", status="in_progress")],
                PR_MERGE_SHA: [],
                PR_HEAD_SHA: [
                    run("select-tests", "success"),
                    run("Validation gate", "success", status="in_progress"),
                ],
            },
        ),
        (
            {
                "github": {
                    "event_name": "workflow_dispatch",
                    "sha": DISPATCH_SHA,
                    "event": {},
                }
            },
            DISPATCH_SHA,
            {
                DISPATCH_SHA: [run("select-tests", "success")],
            },
        ),
    ],
    ids=["push-in-flight-prev-gate", "pull-request-in-flight-base-gate", "workflow-dispatch-no-gate"],
)
def test_cold_typecheck_smoke_proves_current_commit_without_racing_in_flight_gates(
    tmp_path: Path,
    context: Context,
    expected_sha: str,
    checks_by_ref: dict[str, list[dict[str, str]]],
) -> None:
    """INVARIANT: cold-typecheck-scope proves its checked commit using this run's completed prerequisite."""
    smoke = _cold_typecheck_smoke_config()
    inputs = smoke.scope_step["with"]
    assert isinstance(inputs, dict)
    base = _resolve_input(str(inputs["base"]), context)
    head = _resolve_input(str(inputs["head"]), context)
    clean_checks = _resolve_input(str(inputs["clean-base-checks"]), context)

    assert base == expected_sha
    assert head == expected_sha

    proof = _run_action_proof_step(
        clean_base=base,
        clean_base_checks=clean_checks,
        checks_by_ref=checks_by_ref,
    )
    assert proof.queried_refs == [expected_sha]
    assert proof.outputs == {"proven": "true"}
    assert proof.warnings == []

    # Wire the proven output and resolved SHAs into scope.sh to verify end-to-end forwarding to git and impact_cli.
    outputs = execute(
        tmp_path,
        proven_base=proof.outputs["proven"],
        git_ok=True,
        git_script='printf "%s\\n" "$@" > git-args.txt',
        uv=NONE_SCOPE,
        base=base,
        head=head,
    )
    assert outputs["mode"] == "none"
    assert outputs["paths"] == ""
    assert (tmp_path / "git-args.txt").read_text(encoding="utf-8").splitlines() == [
        "fetch",
        "--no-tags",
        "--depth=1",
        "origin",
        expected_sha,
    ]
    uv_args = (tmp_path / "uv-args.txt").read_text(encoding="utf-8").splitlines()
    assert uv_args[uv_args.index("--base") + 1] == expected_sha
    assert uv_args[uv_args.index("--head") + 1] == expected_sha


@pytest.mark.parametrize(
    ("context", "checks_by_ref", "api_error", "expect_warning"),
    [
        (
            {"github": {"event_name": "push", "sha": PUSH_HEAD_SHA, "event": {"before": PREV_MAIN_SHA}}},
            {PUSH_HEAD_SHA: [run("select-tests", "failure")]},
            None,
            False,
        ),
        (
            {"github": {"event_name": "push", "sha": PUSH_HEAD_SHA, "event": {"before": PREV_MAIN_SHA}}},
            {PUSH_HEAD_SHA: [run("select-tests", "success", status="in_progress")]},
            None,
            False,
        ),
        (
            {"github": {"event_name": "push", "sha": PUSH_HEAD_SHA, "event": {"before": PREV_MAIN_SHA}}},
            {
                PUSH_HEAD_SHA: [
                    run("select-tests", "success", "2026-12-21T15:20:00Z"),
                    run("select-tests", "failure", "2026-12-21T15:25:00Z"),
                ]
            },
            None,
            False,
        ),
        (
            {"github": {"event_name": "push", "sha": PUSH_HEAD_SHA, "event": {"before": PREV_MAIN_SHA}}},
            {PUSH_HEAD_SHA: [run("Validation gate", "success")]},
            None,
            False,
        ),
        (
            {
                "github": {
                    "event_name": "pull_request",
                    "sha": PR_MERGE_SHA,
                    "event": {
                        "pull_request": {
                            "base": {"sha": PR_BASE_SHA},
                            "head": {"sha": PR_HEAD_SHA},
                        }
                    },
                }
            },
            {
                # Checks on PR base or synthetic merge SHA must never satisfy an unproven PR head commit.
                PR_BASE_SHA: [run("select-tests", "success"), run("Validation gate", "success")],
                PR_MERGE_SHA: [run("select-tests", "success")],
                PR_HEAD_SHA: [run("Validation gate", "success")],
            },
            None,
            False,
        ),
        (
            {"github": {"event_name": "push", "sha": PUSH_HEAD_SHA, "event": {"before": PREV_MAIN_SHA}}},
            {},
            "Internal Server Error",
            True,
        ),
    ],
    ids=[
        "prerequisite-failed",
        "prerequisite-in-progress",
        "prerequisite-revoked",
        "unrelated-check-only",
        "pr-checks-only-on-base-and-merge-sha",
        "checks-api-error",
    ],
)
def test_cold_typecheck_smoke_negative_controls_fall_back_to_full(
    tmp_path: Path,
    context: Context,
    checks_by_ref: dict[str, list[dict[str, str]]],
    api_error: str | None,
    expect_warning: bool,
) -> None:
    """INVARIANT: missing, failed, running, revoked, or unreadable proof still forces mode=full."""
    smoke = _cold_typecheck_smoke_config()
    inputs = smoke.scope_step["with"]
    assert isinstance(inputs, dict)
    base = _resolve_input(str(inputs["base"]), context)
    head = _resolve_input(str(inputs["head"]), context)
    clean_checks = _resolve_input(str(inputs["clean-base-checks"]), context)

    proof = _run_action_proof_step(
        clean_base=base,
        clean_base_checks=clean_checks,
        checks_by_ref=checks_by_ref,
        api_error=api_error,
    )
    assert proof.outputs == {"proven": "false"}
    assert bool(proof.warnings) is expect_warning

    outputs = execute(
        tmp_path,
        proven_base=proof.outputs["proven"],
        git_ok=True,
        uv=SCOPED,
        base=base,
        head=head,
    )
    assert outputs["mode"] == "full"
    assert f"base {base} has no successful clean-base check run" in outputs["reason"]
    assert outputs["paths"] == ""


def test_cold_typecheck_smoke_workflow_invariants() -> None:
    """INVARIANT: smoke relies on a synchronous unique prerequisite job, no polling, cold runner, and fail-closed fallback."""
    smoke = _cold_typecheck_smoke_config()
    prerequisite = smoke.job["needs"]
    assert prerequisite == "select-tests"
    prerequisite_job = smoke.jobs[prerequisite]
    prerequisite_check_name = prerequisite_job.get("name", prerequisite)
    inputs = smoke.scope_step["with"]
    assert isinstance(inputs, dict)
    assert inputs["clean-base-checks"] == prerequisite_check_name

    # Ensure no other workflow defines a job with the same check-run name, which would create cross-workflow races.
    other_check_names: list[tuple[str, str]] = []
    for path in sorted((ROOT / ".github/workflows").glob("*.y*ml")):
        if path == PUBLIC_ACTIONS_WORKFLOW:
            continue
        other_jobs = yaml.safe_load(path.read_text(encoding="utf-8")).get("jobs", {})
        for job_id, other_job in other_jobs.items():
            check_name = other_job.get("name", job_id)
            if check_name == prerequisite_check_name:
                other_check_names.append((path.name, job_id))
    assert not other_check_names, f"cross-workflow check-run name collision: {other_check_names}"

    # No polling or artificial sleeps anywhere in the smoke job.
    steps = smoke.job["steps"]
    assert isinstance(steps, list)
    for item in steps:
        run_script = item.get("run", "")
        assert not re.search(r"\bsleep\b", run_script), f"polling/delay forbidden in cold-typecheck-scope: {item}"

    # Runner must stay cold (no setup-uv before ./actions/typecheck-scope) and require real mode=none computation.
    scope_index = steps.index(smoke.scope_step)
    assert not any("setup-uv" in item.get("uses", "") for item in steps[:scope_index])
    assert any('test "$MODE" = none' in item.get("run", "") for item in steps[scope_index + 1 :])

    # Fallback execution when planning fails must still fail the job even if another run's select-tests succeeded.
    fallback_guard = next(
        item
        for item in steps
        if "exit 1" in item.get("run", "") and "needs.select-tests.result" in item.get("if", "")
    )
    assert not evaluate(fallback_guard["if"], {"cancelled": False, "needs": {"select-tests": {"result": "success"}}})
    assert evaluate(fallback_guard["if"], {"cancelled": False, "needs": {"select-tests": {"result": "failure"}}})
    assert not evaluate(fallback_guard["if"], {"cancelled": True, "needs": {"select-tests": {"result": "failure"}}})


def test_cold_typecheck_self_comparison_computes_real_none_and_scoped_on_git_repo(tmp_path: Path) -> None:
    """Real Git + pytest_selective check: PR head self-comparison from a merge-commit shallow clone yields none, while real diffs yield scoped."""
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    clone = tmp_path / "clone"
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    subprocess.run(["git", "-C", str(work), "remote", "add", "origin", str(origin)], check=True)

    write(work, "src/pkg/__init__.py", "")
    write(work, "src/pkg/mod.py", "def value() -> int:\n    return 1\n")
    write(work, "src/pkg/other.py", "def other() -> int:\n    return 2\n")
    write(work, "src/pkg/third.py", "def third() -> int:\n    return 3\n")
    write(work, "cold-pyright.json", json.dumps({"include": ["src"]}))
    base_sha = commit(work, "base")
    subprocess.run(["git", "-C", str(work), "push", "-q", "origin", "main"], check=True)

    # Create a PR head commit modifying one checked module and publish it at refs/pull/1/head (like GitHub).
    subprocess.run(["git", "-C", str(work), "checkout", "-q", "-b", "pr-branch"], check=True)
    write(work, "src/pkg/mod.py", "def value() -> int:\n    return 42\n")
    pr_head_sha = commit(work, "pr change")
    subprocess.run(["git", "-C", str(work), "push", "-q", "origin", f"{pr_head_sha}:refs/pull/1/head"], check=True)

    # Create a distinct synthetic merge commit and check out only that commit shallowly (like actions/checkout on PR).
    subprocess.run(["git", "-C", str(work), "checkout", "-q", "main"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(work),
            "-c",
            "user.name=Tests",
            "-c",
            "user.email=tests@example.invalid",
            "merge",
            "--no-ff",
            "-q",
            "-m",
            "synthetic merge",
            pr_head_sha,
        ],
        check=True,
    )
    merge_sha = subprocess.check_output(["git", "-C", str(work), "rev-parse", "HEAD"], text=True).strip()
    subprocess.run(["git", "-C", str(work), "push", "-q", "origin", f"{merge_sha}:refs/pull/1/merge"], check=True)

    subprocess.run(["git", "init", "-q", str(clone)], check=True)
    subprocess.run(["git", "-C", str(clone), "remote", "add", "origin", str(origin)], check=True)
    subprocess.run(["git", "-C", str(clone), "fetch", "--no-tags", "--depth=1", "-q", "origin", "refs/pull/1/merge"], check=True)
    subprocess.run(["git", "-C", str(clone), "checkout", "-q", "FETCH_HEAD"], check=True)
    assert subprocess.check_output(["git", "-C", str(clone), "rev-parse", "HEAD"], text=True).strip() == merge_sha

    # Match scope.sh: fetch the proven PR head commit by SHA and run real typecheck_scope computation.
    subprocess.run(["git", "-C", str(clone), "fetch", "--no-tags", "--depth=1", "-q", "origin", pr_head_sha], check=True)
    config = ImpactConfig(module_roots=["src"], test_roots=[])
    with closing(GraphCache(tmp_path / "graph.sqlite3")) as cache:
        self_result = compute_typecheck_scope(
            clone,
            pr_head_sha,
            pr_head_sha,
            config,
            cache,
            "cold-pyright.json",
            ["pyproject.toml", "uv.lock"],
            0.6,
        )
        assert self_result.mode == "none"
        assert self_result.files == []

        # Negative control: a real base..head diff with a changed module still computes scoped files, never none.
        subprocess.run(["git", "-C", str(clone), "fetch", "--no-tags", "--depth=1", "-q", "origin", base_sha], check=True)
        diff_result = compute_typecheck_scope(
            clone,
            base_sha,
            pr_head_sha,
            config,
            cache,
            "cold-pyright.json",
            ["pyproject.toml", "uv.lock"],
            0.6,
        )
        assert diff_result.mode == "scoped"
        assert diff_result.files == ["src/pkg/mod.py"]
