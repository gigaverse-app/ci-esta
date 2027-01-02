"""Tests for `ci-esta init` / `ci-esta add` scaffold generators (`ci_esta.scaffold`)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from ci_esta.adoption import inspect as inspect_adoption
from ci_esta.checkpoint import Checkpoint, workflow_document
from ci_esta.cli import main as cli_main
from ci_esta.scaffold import (
    DEFAULT_CHECKPOINT_CRON,
    OBSERVER_CONCURRENCY_GROUP,
    PR_EVIDENCE_MARKER,
    Feature,
    generate,
)


def _write(root: Path, rel: str, content: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


@pytest.mark.parametrize("sticky", [True, False])
def test_observer_parses_cleanly_and_has_zero_sticky_concurrency_warnings(tmp_path: Path, sticky: bool) -> None:
    """Critical invariant I1: generated observe-ci.yml parses with yaml.safe_load and passes adoption.py."""
    _write(
        tmp_path,
        ".github/workflows/ci.yml",
        """name: Main CI
on:
  pull_request:
  push:
    branches: [main]
concurrency:
  group: ci-${{ github.ref }}
  cancel-in-progress: true
jobs:
  tests:
    name: Unit tests
    runs-on: ubuntu-latest
    timeout-minutes: 15
    steps:
      - run: uv run pytest
  gate:
    name: Validation gate
    needs: [tests]
    if: always()
    runs-on: ubuntu-latest
    timeout-minutes: 5
    steps:
      - uses: gigaverse-app/ci-esta/actions/validation-gate@v1
""",
    )

    result = generate(Feature.OBSERVER, root=tmp_path, sticky=sticky)
    parsed = yaml.safe_load(result.content)
    assert isinstance(parsed, dict)

    # YAML 1.1 parses bare `on` as boolean True.
    events = parsed.get("on", parsed.get(True))
    assert events["workflow_run"]["workflows"] == ["Main CI"]
    assert events["workflow_run"]["types"] == ["requested", "completed"]

    expected_perm = "write" if sticky else "read"
    assert parsed["permissions"]["pull-requests"] == expected_perm

    jobs = parsed["jobs"]
    assert "report" in jobs
    assert ("report-start" in jobs) is sticky

    expected_concurrency = {"group": OBSERVER_CONCURRENCY_GROUP, "cancel-in-progress": False}
    for job_id, job in jobs.items():
        assert job["concurrency"] == expected_concurrency, job_id
        assert job["timeout-minutes"] == 5
        obs_steps = [step for step in job["steps"] if "actions/ci-observability@v1" in step.get("uses", "")]
        assert len(obs_steps) == 1
        inputs = obs_steps[0]["with"]
        assert "pull-request-number" in inputs
        assert inputs["post-sticky"] == ("true" if sticky else "false")
        assert json.loads(inputs["required-gates-json"]) == [
            {"kind": "actions_job", "job_name": "Validation gate"}
        ]

    # Write observer into the repo and verify adoption.py emits zero sticky-concurrency, sticky-permissions, or reporting warnings.
    _write(tmp_path, ".github/workflows/observe-ci.yml", result.content)
    adoption = inspect_adoption(tmp_path)
    suggestion_ids = {item.id for item in adoption.suggestions}
    assert "sticky-concurrency" not in suggestion_ids
    assert "sticky-permissions" not in suggestion_ids
    assert "reporting" not in suggestion_ids
    assert "no-time-limit" not in suggestion_ids
    assert "no-cancel-rule" not in suggestion_ids
    assert "head_branch" in OBSERVER_CONCURRENCY_GROUP
    if sticky:
        assert "workflow_run.event == 'pull_request'" in jobs["report-start"]["if"]


def test_observer_explicit_overrides_and_special_characters_are_yaml_safe(tmp_path: Path) -> None:
    result = generate(
        Feature.OBSERVER,
        root=tmp_path,
        workflow_name="CI: Build & Test",
        gate="Gate: 'All' Checks",
        sticky=True,
    )
    parsed = yaml.safe_load(result.content)
    events = parsed.get("on", parsed.get(True))
    assert events["workflow_run"]["workflows"] == ["CI: Build & Test"]
    gates = json.loads(parsed["jobs"]["report"]["steps"][0]["with"]["required-gates-json"])
    assert gates == [{"kind": "actions_job", "job_name": "Gate: 'All' Checks"}]


def test_observer_auto_detects_single_job_and_handles_empty_repo(tmp_path: Path) -> None:
    empty_result = generate(Feature.OBSERVER, root=tmp_path)
    empty_parsed = yaml.safe_load(empty_result.content)
    assert empty_parsed.get("on", empty_parsed.get(True))["workflow_run"]["workflows"] == ["CI"]
    assert json.loads(empty_parsed["jobs"]["report"]["steps"][0]["with"]["required-gates-json"]) == []
    assert empty_result.notes

    _write(
        tmp_path,
        ".github/workflows/test.yml",
        """name: Tests
on: [pull_request]
jobs:
  check:
    name: Pytest suite
    runs-on: ubuntu-latest
    steps:
      - run: pytest
""",
    )
    detected = generate(Feature.OBSERVER, root=tmp_path)
    parsed = yaml.safe_load(detected.content)
    assert parsed.get("on", parsed.get(True))["workflow_run"]["workflows"] == ["Tests"]
    assert json.loads(parsed["jobs"]["report"]["steps"][0]["with"]["required-gates-json"]) == [
        {"kind": "actions_job", "job_name": "Pytest suite"}
    ]


def test_evidence_reuse_snippet_is_yaml_quoted_and_passes_adoption_checks(tmp_path: Path) -> None:
    """Critical invariant I2: PR evidence marker is double-quoted so YAML never truncates at `#`."""
    _write(
        tmp_path,
        ".github/workflows/ci.yml",
        """name: CI
on: [pull_request, push]
jobs:
  backend:
    name: Backend tests
    runs-on: ubuntu-latest
    steps:
      - run: pytest
""",
    )
    result = generate(Feature.EVIDENCE_REUSE, root=tmp_path)
    assert f'name: "{PR_EVIDENCE_MARKER}"' in result.content

    parsed = yaml.safe_load(result.content)
    assert parsed["permissions"] == {
        "actions": "read",
        "checks": "read",
        "contents": "read",
        "pull-requests": "read",
    }
    plan_steps = parsed["jobs"]["plan"]["steps"]
    marker_steps = [step for step in plan_steps if step.get("name") == PR_EVIDENCE_MARKER]
    assert len(marker_steps) == 1
    resolve_step = next(step for step in plan_steps if "resolve-lane-evidence@v1" in step.get("uses", ""))
    assert json.loads(resolve_step["with"]["lanes"]) == {"backend": "Backend tests"}
    assert resolve_step["with"]["reuse-after-merge"] == "true"

    # Assemble into a full workflow and confirm adoption.py accepts receipt, lanes, and ownership marker.
    full_workflow = "name: CI\non: [pull_request, push]\n" + result.content
    _write(tmp_path, ".github/workflows/ci.yml", full_workflow)
    adoption = inspect_adoption(tmp_path)
    suggestion_ids = {item.id for item in adoption.suggestions}
    assert "reuse-receipt" not in suggestion_ids
    assert "reuse-no-lanes" not in suggestion_ids
    assert "reuse-ownership-marker" not in suggestion_ids
    assert "reuse-after-merge-permissions" not in suggestion_ids
    assert "resolve-lane-evidence-permissions" not in suggestion_ids


def test_evidence_reuse_snippet_defaults_to_per_lane_lanes_config_and_receipts(tmp_path: Path) -> None:
    """Multi-lane scaffold emits per-lane lanes-config + plural receipts and triggers zero lane-scoping warnings."""
    _write(
        tmp_path,
        ".github/workflows/ci.yml",
        """name: CI
on: [pull_request, push]
jobs:
  backend:
    name: Backend tests
    runs-on: ubuntu-latest
    steps:
      - run: pytest
  frontend:
    name: Frontend tests
    runs-on: ubuntu-latest
    steps:
      - run: bun test
""",
    )
    result = generate(Feature.EVIDENCE_REUSE, root=tmp_path)
    assert "ci-esta replay" in result.content
    assert result.notes and "ci-esta replay" in result.notes[0]

    parsed = yaml.safe_load(result.content)
    assert parsed["jobs"]["plan"]["outputs"]["receipts"] == "${{ steps.evidence.outputs.receipts || '{}' }}"
    resolve_step = next(
        step for step in parsed["jobs"]["plan"]["steps"] if "resolve-lane-evidence@v1" in step.get("uses", "")
    )
    assert resolve_step["with"]["lanes-config"] == ".github/ci-lanes.json"
    assert "input-paths" not in resolve_step["with"]
    assert json.loads(resolve_step["with"]["lanes"]) == {
        "backend": "Backend tests",
        "frontend": "Frontend tests",
    }

    for lane_key in ("backend", "frontend"):
        assert lane_key in parsed["jobs"]
        receipt_step = parsed["jobs"][lane_key]["steps"][-1]
        assert f"fromJSON(needs.plan.outputs.receipts || '{{}}').{lane_key}" in receipt_step["name"]

    # Assemble into a full workflow with the matching narrow .github/ci-lanes.json and confirm zero warnings.
    _write(
        tmp_path,
        ".github/ci-lanes.json",
        json.dumps(
            {
                "global_inputs": [".github/ci-lanes.json", ".github/workflows/ci.yml"],
                "lanes": {
                    "backend": {"inputs": ["backend/**"]},
                    "frontend": {"inputs": ["frontend/**"]},
                },
            }
        ),
    )
    full_workflow = "name: CI\non: [pull_request, push]\n" + result.content
    _write(tmp_path, ".github/workflows/ci.yml", full_workflow)
    adoption = inspect_adoption(tmp_path)
    suggestion_ids = {item.id for item in adoption.suggestions}
    assert not {
        "reuse-receipt",
        "per-lane-receipt-mismatch",
        "coarse-lane-inputs",
        "overbroad-global-inputs",
        "reuse-no-lanes",
        "reuse-ownership-marker",
        "reuse-after-merge-permissions",
        "resolve-lane-evidence-permissions",
    } & suggestion_ids


def test_evidence_reuse_quotes_yaml_special_job_names_and_rejects_invalid_lane_keys(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    result = generate(Feature.EVIDENCE_REUSE, root=tmp_path, lanes={"api_tests": "yes"})
    parsed = yaml.safe_load(result.content)
    assert parsed["jobs"]["api_tests"]["name"] == "yes"

    assert cli_main(["add", "evidence-reuse", "--lanes", '{"bad key": "Tests"}']) == 2
    assert "valid job IDs" in capsys.readouterr().err


def test_lint_ci_code_and_measure_runner_cpu_snippets_parse_cleanly(tmp_path: Path) -> None:
    lint_result = generate(Feature.LINT_CI_CODE, root=tmp_path)
    lint_parsed = yaml.safe_load(lint_result.content)
    steps = lint_parsed["jobs"]["lint-ci-code"]["steps"]
    uses_list = [step.get("uses", "") for step in steps]
    assert "gigaverse-app/ci-esta/actions/collect-ci-changes@v1" in uses_list
    assert "gigaverse-app/ci-esta/actions/lint-ci-code@v1" in uses_list
    lint_step = next(step for step in steps if "lint-ci-code@v1" in step.get("uses", ""))
    assert lint_step["with"]["head-sha"] == "${{ github.sha }}"
    assert lint_step["with"]["workflow-files"] == "${{ steps.ci-changes.outputs.workflow-files }}"

    cpu_result = generate(Feature.MEASURE_RUNNER_CPU, root=tmp_path)
    cpu_parsed = yaml.safe_load(cpu_result.content)
    assert cpu_parsed["steps"] == [
        {"name": "Measure runner CPU", "uses": "gigaverse-app/ci-esta/actions/measure-runner-cpu@v1"}
    ]


def test_weekly_checkpoint_delegates_directly_to_checkpoint_module(tmp_path: Path) -> None:
    """Invariant I4: weekly-checkpoint matches checkpoint.workflow_document() with zero duplication."""
    _write(tmp_path, ".github/workflows/ci.yml", "name: CI\non: [pull_request]\njobs: {}\n")
    result = generate(Feature.WEEKLY_CHECKPOINT, root=tmp_path, cron="0 4 * * 0", ref="main")
    expected = workflow_document(Checkpoint(workflows=["ci.yml"], ref="main"), "0 4 * * 0")
    assert yaml.safe_load(result.content) == expected
    assert result.default_path == ".github/workflows/weekly-checkpoint.yml"

    default_result = generate(Feature.WEEKLY_CHECKPOINT, root=tmp_path)
    assert yaml.safe_load(default_result.content) == workflow_document(
        Checkpoint(workflows=["ci.yml"]), DEFAULT_CHECKPOINT_CRON
    )


def test_cli_init_and_add_stdout_default_write_and_overwrite_protection(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Invariant I3: default prints to stdout; --write creates file; existing file requires --force."""
    # Default prints to stdout without touching disk.
    assert cli_main(["init", "observer", "--root", str(tmp_path)]) == 0
    stdout = capsys.readouterr().out
    assert "workflow_run:" in stdout
    observer_path = tmp_path / ".github/workflows/observe-ci.yml"
    assert not observer_path.exists()

    # --write writes the default file.
    assert cli_main(["init", "observer", "--root", str(tmp_path), "--write"]) == 0
    capsys.readouterr()
    assert observer_path.is_file()
    original = observer_path.read_text(encoding="utf-8")

    # Refuses to overwrite without --force.
    assert cli_main(["init", "observer", "--root", str(tmp_path), "--no-sticky", "--write"]) == 2
    err = capsys.readouterr().err
    assert "--force" in err
    assert observer_path.read_text(encoding="utf-8") == original

    # Overwrites when --force is passed.
    assert cli_main(["init", "observer", "--root", str(tmp_path), "--no-sticky", "--write", "--force"]) == 0
    capsys.readouterr()
    updated = yaml.safe_load(observer_path.read_text(encoding="utf-8"))
    assert updated["permissions"]["pull-requests"] == "read"
    assert "report-start" not in updated["jobs"]

    # --dry-run overrides --write.
    custom_out = tmp_path / "custom.yml"
    assert cli_main(["add", "measure-runner-cpu", "--output", str(custom_out), "--dry-run"]) == 0
    assert not custom_out.exists()
    assert "measure-runner-cpu@v1" in capsys.readouterr().out

    # Snippet-only feature refuses --write without --output.
    assert cli_main(["add", "evidence-reuse", "--root", str(tmp_path), "--write"]) == 2
    assert "--output" in capsys.readouterr().err

    # Explicit --output works for snippets too.
    assert cli_main(["add", "evidence-reuse", "--root", str(tmp_path), "--output", str(custom_out)]) == 0
    capsys.readouterr()
    assert PR_EVIDENCE_MARKER in custom_out.read_text(encoding="utf-8")


def test_cargo_workflow_detects_rust_toolchain_and_uses_fail_open_guards(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import shutil
    import subprocess

    # 1. No rust-toolchain.toml -> defaults to dtolnay/rust-toolchain@stable.
    default_res = generate(Feature.CARGO, root=tmp_path)
    assert default_res.default_path == ".github/workflows/rust-ci.yml"
    parsed = yaml.safe_load(default_res.content)
    jobs = parsed["jobs"]
    assert set(jobs) == {"plan", "check", "test", "validation-gate"}

    plan_step = next(s for s in jobs["plan"]["steps"] if "actions/plan-work@v1" in s.get("uses", ""))
    assert plan_step["with"]["install-cargo-selective"] == "true"
    assert any(s.get("uses") == "dtolnay/rust-toolchain@stable" for s in jobs["plan"]["steps"])

    assert "toJSON(fromJSON(needs.plan.outputs.lanes || '{}').check) != 'false'" in jobs["check"]["if"]
    check_run = next(s["run"] for s in jobs["check"]["steps"] if "run" in s)
    assert "|| '--workspace'" in check_run
    assert "--locked" not in check_run

    assert "toJSON(fromJSON(needs.plan.outputs.lanes || '{}').test) != 'false'" in jobs["test"]["if"]
    cargo_step = next(s for s in jobs["test"]["steps"] if "actions/run-cargo-tests@v1" in s.get("uses", ""))
    assert cargo_step["with"]["install-cargo-selective"] == "true"
    assert cargo_step["with"]["doctests"] == "true"

    gate = jobs["validation-gate"]
    assert gate["if"] == "${{ !cancelled() }}"
    assert gate["needs"] == ["plan", "check", "test"]
    gate_with = gate["steps"][0]["with"]
    assert gate_with["planner"] == "plan"
    assert gate_with["lanes"] == "${{ needs.plan.outputs.lanes || '{}' }}"
    assert json.loads(gate_with["lane-jobs"]) == {"check": ["check"], "test": ["test"]}

    # 2. Cargo.lock present -> includes --locked; explicit ref overrides default branch.
    _write(tmp_path, "Cargo.lock", "version = 3\n")
    locked_res = generate(Feature.CARGO, root=tmp_path, ref="master")
    locked_parsed = yaml.safe_load(locked_res.content)
    locked_check_run = next(s["run"] for s in locked_parsed["jobs"]["check"]["steps"] if "run" in s)
    assert "--locked" in locked_check_run
    events = locked_parsed.get("on", locked_parsed.get(True))
    assert events["push"]["branches"] == ["master"]
    cache_step = next(s for s in locked_parsed["jobs"]["check"]["steps"] if "rust-cache" in s.get("uses", ""))
    assert cache_step["with"]["save-if"] == "${{ github.ref == 'refs/heads/master' }}"

    # 3. Git repo with origin/HEAD -> master auto-detects default branch.
    git_repo = tmp_path / "git-master"
    subprocess.run(["git", "init", "-q", "-b", "master", str(git_repo)], check=True)
    _write(git_repo, "Cargo.toml", '[package]\nname = "demo"\nversion = "0.1.0"\n')
    subprocess.run(
        ["git", "-C", str(git_repo), "-c", "user.name=T", "-c", "user.email=t@e", "add", "."], check=True
    )
    subprocess.run(
        ["git", "-C", str(git_repo), "-c", "user.name=T", "-c", "user.email=t@e", "commit", "-qm", "init"], check=True
    )
    detected_master = yaml.safe_load(generate(Feature.CARGO, root=git_repo).content)
    assert detected_master.get("on", detected_master.get(True))["push"]["branches"] == ["master"]

    # 4. Pinned rust-toolchain.toml version -> dtolnay/rust-toolchain@1.88.0.
    _write(tmp_path, "rust-toolchain.toml", '[toolchain]\nchannel = "1.88.0"\n')
    pinned_res = generate(Feature.CARGO, root=tmp_path)
    pinned_parsed = yaml.safe_load(pinned_res.content)
    for job_id in ("plan", "check", "test"):
        assert any(s.get("uses") == "dtolnay/rust-toolchain@1.88.0" for s in pinned_parsed["jobs"][job_id]["steps"])

    # 3. Dated nightly channel -> dtolnay/rust-toolchain@master with explicit toolchain input.
    _write(tmp_path, "rust-toolchain.toml", '[toolchain]\nchannel = "nightly-2026-01-01"\n')
    nightly_res = generate(Feature.CARGO, root=tmp_path)
    nightly_parsed = yaml.safe_load(nightly_res.content)
    tc_step = next(s for s in nightly_parsed["jobs"]["plan"]["steps"] if "dtolnay/rust-toolchain" in s.get("uses", ""))
    assert tc_step["uses"] == "dtolnay/rust-toolchain@master"
    assert tc_step["with"]["toolchain"] == "nightly-2026-01-01"

    # 4. CLI --write creates .github/workflows/rust-ci.yml and passes adoption + actionlint checks.
    _write(tmp_path, "rust-toolchain.toml", '[toolchain]\nchannel = "1.88.0"\n')
    assert cli_main(["init", "cargo", "--root", str(tmp_path), "--write"]) == 0
    capsys.readouterr()
    workflow_path = tmp_path / ".github/workflows/rust-ci.yml"
    assert workflow_path.is_file()

    adoption = inspect_adoption(tmp_path)
    suggestion_ids = {item.id for item in adoption.suggestions}
    assert "no-time-limit" not in suggestion_ids
    assert "no-cancel-rule" not in suggestion_ids
    assert "gate-indirect" not in suggestion_ids

    actionlint = shutil.which("actionlint")
    if actionlint is not None:
        lint = subprocess.run([actionlint, "-shellcheck=-", str(workflow_path)], capture_output=True, text=True)
        assert lint.returncode == 0, lint.stdout + lint.stderr


def test_init_cargo_end_to_end_plans_compile_error_and_skips_readme(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """GV R1 & CA R1 #1: end-to-end 3-crate workspace with `ci-esta init cargo --write` and real `plan_work`."""
    import os
    import shutil
    import stat
    import subprocess

    if shutil.which("cargo") is None:
        pytest.skip("requires cargo")

    from ci_esta.testing.cargo.graph import package_graph
    from ci_esta.testing.cargo.workspace import load_workspace
    from ci_esta.testing.lane_inference import resolve
    from ci_esta.testing.work_plan import plan_work
    from ci_esta.testing.workflow_adoption import check as check_workflow
    from tests.testing.git_repo import commit

    repo = tmp_path / "rust-ws"
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _write(repo, "Cargo.toml", '[workspace]\nmembers = ["crates/alpha", "crates/beta", "crates/gamma"]\nresolver = "2"\n')
    _write(repo, "crates/alpha/Cargo.toml", '[package]\nname = "alpha"\nversion = "0.1.0"\nedition = "2021"\n')
    _write(repo, "crates/alpha/src/lib.rs", "pub fn value() -> i32 { 1 }\n#[test] fn alpha_ok() { assert_eq!(value(), 1); }\n")
    _write(
        repo,
        "crates/beta/Cargo.toml",
        '[package]\nname = "beta"\nversion = "0.1.0"\nedition = "2021"\n[dependencies]\nalpha = { path = "../alpha" }\n',
    )
    _write(repo, "crates/beta/src/lib.rs", "pub fn doubled() -> i32 { alpha::value() * 2 }\n#[test] fn beta_ok() { assert_eq!(doubled(), 2); }\n")
    _write(repo, "crates/gamma/Cargo.toml", '[package]\nname = "gamma"\nversion = "0.1.0"\nedition = "2021"\n')
    _write(repo, "crates/gamma/src/lib.rs", "pub fn other() -> i32 { 3 }\n#[test] fn gamma_ok() { assert_eq!(other(), 3); }\n")
    _write(repo, "README.md", "# Demo workspace\n")
    subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=repo, check=True, capture_output=True)

    assert cli_main(["init", "cargo", "--root", str(repo), "--write"]) == 0
    capsys.readouterr()
    workflow_path = repo / ".github/workflows/rust-ci.yml"
    assert workflow_path.is_file()
    base = commit(repo)

    # Generated workflow passes both actionlint and CI-esta's own workflow-adoption gate/lane check.
    actionlint = shutil.which("actionlint")
    if actionlint is not None:
        lint = subprocess.run([actionlint, "-shellcheck=-", str(workflow_path)], capture_output=True, text=True)
        assert lint.returncode == 0, lint.stdout + lint.stderr
    assert "passed" in check_workflow(workflow_path, None, repo, "Validation gate").lower()

    # Provide a module-precision fake `cargo-selective` (modeling `install-cargo-selective: 'true'`).
    ws = load_workspace(repo)
    tracked = set(subprocess.check_output(["git", "ls-files"], cwd=repo, text=True).splitlines())
    mod_graph = package_graph(ws, tracked).model_copy(update={"precision": "module"})
    fake_bin = tmp_path / "fake-bin"
    fake_bin.mkdir()
    fake_cs = fake_bin / "cargo-selective"
    fake_cs.write_text(f"#!/bin/sh\ncat <<'EOF'\n{mod_graph.model_dump_json()}\nEOF\n", encoding="utf-8")
    fake_cs.chmod(fake_cs.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ['PATH']}")

    # Positive control: compile_error! in alpha selects BOTH check and test, scopes check to alpha + beta (not gamma),
    # and running `cargo check` with the planned flags fails loudly on `broken alpha`.
    _write(repo, "crates/alpha/src/lib.rs", 'compile_error!("broken alpha");\n')
    head_broken = commit(repo)
    resolved_broken = resolve(repo, base, head_broken, None)
    plan_broken = plan_work(
        repo,
        resolved_broken.config,
        base,
        head_broken,
        rules=resolved_broken.rules,
        runner_roots=resolved_broken.runner_roots,
    )
    assert plan_broken.lanes == {"check": True, "test": True}, plan_broken.lane_reasons
    assert plan_broken.cargo_packages == {"check": "-p alpha -p beta"}

    check_proc = subprocess.run(
        ["cargo", "check", "--offline", "--all-targets", "--locked", *plan_broken.cargo_packages["check"].split()],
        cwd=repo,
        capture_output=True,
        text=True,
    )
    assert check_proc.returncode != 0
    assert "broken alpha" in check_proc.stderr

    # Negative control: README.md-only edit skips both check and test.
    _write(repo, "README.md", "# Demo workspace (updated docs)\n")
    head_docs = commit(repo)
    resolved_docs = resolve(repo, head_broken, head_docs, None)
    plan_docs = plan_work(
        repo,
        resolved_docs.config,
        head_broken,
        head_docs,
        rules=resolved_docs.rules,
        runner_roots=resolved_docs.runner_roots,
    )
    assert plan_docs.lanes == {"check": False, "test": False}, plan_docs.lane_reasons
    assert plan_docs.cargo_packages == {}
