"""Positive and negative controls for runner-scoped lanes, zero-config Cargo, unmapped Cargo targets, and [patch]."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest
from pytest_selective.ci import Lane, LaneConfig
from pytest_selective.impact_models import ImpactConfig

from ci_esta.adoption import CARGO_NEXTEST, CARGO_TEST
from ci_esta.testing import planner_tools as bun_runtime
from ci_esta.testing.cargo.graph import package_graph
from ci_esta.testing.cargo.lanes import cargo_lane_reasons
from ci_esta.testing.cargo.workspace import load_workspace
from ci_esta.testing.cargo_targets import CARGO_TEST_COMMAND
from ci_esta.testing.lane_inference import LaneRunner, cargo_command_lanes, infer, resolve
from ci_esta.testing.lane_report import main as lanes_main
from ci_esta.testing.lane_report import template
from ci_esta.testing.work_plan import main as work_plan_main
from ci_esta.testing.work_plan import plan_work
from ci_esta.workflow_graph import WorkflowGraph
from tests.testing.git_repo import commit, write

ROOT = Path(__file__).resolve().parents[2]
HAS_CARGO = shutil.which("cargo") is not None
HAS_BUN = shutil.which("bun") is not None
_REQUIRE_NEXTEST_IN_CI = os.environ.get("CI_REQUIRE_CARGO_NEXTEST") == "1"


def requires_cargo(fn):
    if HAS_CARGO:
        return fn
    if _REQUIRE_NEXTEST_IN_CI:
        def _fail(*_args, **_kwargs):
            pytest.fail("cargo is required when CI_REQUIRE_CARGO_NEXTEST=1")

        _fail.__name__ = fn.__name__
        return _fail
    return pytest.mark.skip(reason="cargo is required")(fn)


def requires_bun(fn):
    if HAS_BUN:
        return fn
    return pytest.mark.skip(reason="bun is required")(fn)


def _load_per_lane_inputs():
    module_path = ROOT / "actions/resolve-lane-evidence/per_lane_inputs.py"
    spec = importlib.util.spec_from_file_location("per_lane_inputs_w2a_test", module_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _init_git(repo: Path) -> None:
    subprocess.run(["git", "init", "-q", str(repo)], check=True)


def _write_fake_cargo_selective_module_graph(tmp_path: Path, repo: Path) -> Path:
    """Create a fake `cargo-selective` emitting a module-precision graph from the real package graph."""
    ws = load_workspace(repo)
    files = set(subprocess.check_output(["git", "ls-files"], cwd=repo, text=True).splitlines())
    graph = package_graph(ws, files).model_copy(update={"precision": "module"})
    fake = tmp_path / "bin" / "cargo-selective"
    fake.parent.mkdir(parents=True, exist_ok=True)
    fake.write_text(f"#!/bin/sh\ncat <<'EOF'\n{graph.model_dump_json()}\nEOF\n", encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    return fake


# ---------------------------------------------------------------------------
# S1: Zero-config Cargo lanes & canonical regexes
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("cargo test --workspace", True),
        ("cargo test --doc", True),
        ("cargo +nightly test --all-features", True),
        ("cargo t", True),
        ("cargo +1.82.0 t --lib", True),
        ("cargo nextest run --workspace", True),
        ("cargo +nightly nextest run -p core", True),
        ("cargo llvm-cov --lcov", True),
        ("cargo llvm-cov nextest --workspace", True),
        ("cargo +nightly llvm-cov nextest", True),
        ("cargo hack --feature-powerset test", True),
        ("cargo hack --each-feature nextest run", True),
        ("cargo insta test", True),
        ("cargo +stable insta test --review", True),
        ("cargo +${{ matrix.rust }} test --workspace", True),
        ("cargo --locked test", True),
        ("cargo -q test", True),
        ("cargo -vv --offline --color always test", True),
        ("cargo miri test", True),
        ("cargo +nightly miri test", True),
        ("cargo careful test", True),
        ("cargo nextest r --workspace", True),
        ("cargo hack --each-feature nextest r", True),
        ("FOO=1 cargo test", True),
        ("(cargo test)", True),
        # Non-test Cargo commands must not match
        ("cargo check --workspace", False),
        ("cargo --locked check --workspace", False),
        ("cargo clippy --all-targets", False),
        ("cargo build --release", False),
        ("cargo doc --no-deps", False),
        ("cargo fmt --check", False),
        ("cargo tree", False),
        ("cargo miri run", False),
        ("cargo careful build", False),
        ("cargo nextest archive --archive-file out.tar.zst", False),
        ("cargo hack check", False),
        ("mycargo test", False),
        ("cargo test-helper", False),
    ],
)
def test_cargo_test_command_regex_coverage(command: str, expected: bool) -> None:
    assert bool(CARGO_TEST_COMMAND.search(command)) is expected


def test_adoption_cargo_test_keeps_doc_exclusion() -> None:
    assert CARGO_TEST.search("cargo test --workspace")
    assert CARGO_TEST.search("cargo +nightly test --workspace")
    assert not CARGO_TEST.search("cargo test --doc")
    assert CARGO_TEST_COMMAND.search("cargo test --doc")
    assert CARGO_NEXTEST.search("cargo nextest run")
    assert CARGO_NEXTEST.search("cargo +nightly nextest run")


@requires_cargo
def test_s1_zero_config_cargo_test_lane_selects_rust_edit(tmp_path: Path, capsys) -> None:
    """S1 positive control: zero-config repo with `cargo test --workspace` selects `rust` on `src/lib.rs` edit."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        ".github/workflows/ci.yml",
        """\
on: [pull_request]
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{ steps.plan.outputs.lanes }}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
  rust:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).rust }}
    runs-on: ubuntu-latest
    steps:
      - run: cargo test --workspace
""",
    )
    write(repo, "Cargo.toml", '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "src/lib.rs", "pub fn val() -> i32 { 1 }\n#[test] fn ok() { assert_eq!(val(), 1); }\n")
    subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=repo, check=True, capture_output=True)
    base = commit(repo)

    resolved = infer(repo, base, base)
    assert resolved.config.lanes["rust"].roots == ["."]
    assert resolved.runner_roots["rust"] == {LaneRunner.CARGO: ["."]}
    assert cargo_command_lanes(WorkflowGraph(repo, base)) == {"rust"}

    write(repo, "src/lib.rs", "pub fn val() -> i32 { 2 }\n#[test] fn ok() { assert_eq!(val(), 2); }\n")
    head = commit(repo)
    assert work_plan_main(["--repo", str(repo), "--base", base, "--head", head]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["lanes"] == {"rust": True}, payload["lane_reasons"]
    assert any("affected Cargo test: src/lib.rs" in reason for reason in payload["lane_reasons"]["rust"])


def test_zero_config_run_cargo_tests_action_and_nested_manifest_root(tmp_path: Path) -> None:
    """`run-cargo-tests` action and nested Cargo workspace commands infer the ancestor manifest directory."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        ".github/workflows/ci.yml",
        """\
on: [pull_request]
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{ steps.plan.outputs.lanes }}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
  action_rust:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).action_rust }}
    runs-on: ubuntu-latest
    steps:
      - uses: gigaverse-app/ci-esta/actions/run-cargo-tests@v1
        with:
          manifest-path: backend/Cargo.toml
  cmd_rust:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).cmd_rust }}
    runs-on: ubuntu-latest
    steps:
      - working-directory: backend/crates/api
        run: cargo test -p api
  custom:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).custom }}
    runs-on: ubuntu-latest
    steps:
      - run: just test
""",
    )
    write(repo, "backend/Cargo.toml", '[workspace]\nmembers = ["crates/api"]\n')
    write(repo, "backend/crates/api/Cargo.toml", '[package]\nname = "api"\nversion = "0.1.0"\n')
    write(repo, "backend/crates/api/src/lib.rs", "#[test] fn ok() {}\n")
    base = commit(repo)

    graph = WorkflowGraph(repo, base)
    assert cargo_command_lanes(graph) == {"action_rust", "cmd_rust"}

    resolved = infer(repo, base, base)
    assert resolved.runner_roots["action_rust"] == {LaneRunner.CARGO: ["backend"]}
    assert resolved.runner_roots["cmd_rust"] == {LaneRunner.CARGO: ["backend"]}
    # Positive control: `just test` lane without `runners` behaves as today (unscoped, job input).
    assert "custom" not in resolved.runner_roots
    assert resolved.config.lanes["custom"].roots == []
    assert resolved.config.lanes["custom"].inputs == [".github/workflows/ci.yml#custom"]


def test_inferred_graph_test_roots_excludes_cargo_roots(tmp_path: Path) -> None:
    """Inferred `graph.test_roots` must omit Cargo roots so `["."]` does not widen Python discovery."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        ".github/workflows/ci.yml",
        """\
on: [pull_request]
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{ steps.plan.outputs.lanes }}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
  py:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).py }}
    runs-on: ubuntu-latest
    steps:
      - run: pytest tests/unit
  rust:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).rust }}
    runs-on: ubuntu-latest
    steps:
      - run: cargo test --workspace
""",
    )
    write(repo, "Cargo.toml", '[package]\nname = "demo"\nversion = "0.1.0"\n')
    write(repo, "src/lib.rs", "#[test] fn ok() {}\n")
    write(repo, "tests/unit/test_a.py", "def test_a(): assert True\n")
    base = commit(repo)

    resolved = infer(repo, base, base)
    assert resolved.config.graph.test_roots == ["tests/unit"]
    assert resolved.lanes_for(LaneRunner.PYTHON)["rust"].roots == []
    assert "rust" not in resolved.lanes_for(LaneRunner.BUN)
    assert resolved.lanes_for(LaneRunner.CARGO)["rust"].roots == ["."]


# ---------------------------------------------------------------------------
# D2: Lane config `runners` validation, `parse_lanes_config`, and `lanes --write`
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lane_doc", "match"),
    [
        ({"roots": ["."], "runners": []}, "non-empty list"),
        ({"roots": ["."], "runners": ["ruby"]}, "unknown runner"),
        ({"roots": ["."], "runners": "cargo"}, "non-empty list"),
        ({"inputs": [".node-version"], "runners": ["cargo"]}, "without non-empty 'roots'"),
    ],
)
def test_invalid_runners_config_fails_with_exit_2(tmp_path: Path, capsys, lane_doc: dict, match: str) -> None:
    repo = tmp_path / "repo"
    _init_git(repo)
    write(repo, "README.md", "# demo\n")
    cfg = tmp_path / "lanes.json"
    cfg.write_text(
        json.dumps(
            {
                "graph": {"module_roots": ["."], "test_roots": ["tests"]},
                "lanes": {"rust": lane_doc},
            }
        ),
        encoding="utf-8",
    )
    base = commit(repo)

    with pytest.raises(ValueError, match=match):
        resolve(repo, base, base, cfg)
    assert work_plan_main(["--repo", str(repo), "--config", str(cfg), "--base", base, "--head", base]) == 2
    assert match in capsys.readouterr().err
    assert lanes_main(["--repo", str(repo), "--config", str(cfg)]) == 2
    assert match in capsys.readouterr().err


def test_parse_lanes_config_refuses_reuse_for_runners_lane() -> None:
    """Positive control: `parse_lanes_config` refuses receipt reuse for any valid `runners` lane (non-empty roots)."""
    per_lane = _load_per_lane_inputs()
    raw = json.dumps(
        {
            "global_inputs": [".node-version"],
            "lanes": {
                "rust": {
                    "roots": ["."],
                    "runners": ["cargo"],
                    "inputs": [".node-version"],
                }
            },
        }
    )
    parsed = per_lane.parse_lanes_config(raw)
    assert parsed.lanes["rust"].unsupported_reason is not None
    assert "roots" in parsed.lanes["rust"].unsupported_reason


def test_lane_report_template_emits_runners_and_omits_mixed_root_lanes(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        ".github/workflows/ci.yml",
        """\
on: [pull_request]
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{ steps.plan.outputs.lanes }}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
  rust:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).rust }}
    runs-on: ubuntu-latest
    steps:
      - run: cargo test --workspace
  mixed:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).mixed }}
    runs-on: ubuntu-latest
    steps:
      - run: vitest apps/web
      - run: cargo test --workspace
  py:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).py }}
    runs-on: ubuntu-latest
    steps:
      - run: pytest tests/unit
""",
    )
    write(repo, "Cargo.toml", '[package]\nname = "demo"\nversion = "0.1.0"\n')
    write(repo, "src/lib.rs", "#[test] fn ok() {}\n")
    write(repo, "apps/web/app.test.ts", "// test\n")
    write(repo, "tests/unit/test_a.py", "def test_a(): assert True\n")
    base = commit(repo)

    resolved = infer(repo, base, base)
    written = template(resolved)
    lanes = written["lanes"]
    assert isinstance(lanes, dict)
    assert lanes["rust"] == {"roots": ["."], "runners": ["cargo"]}
    assert lanes["py"] == {"roots": ["tests/unit"]}
    # `mixed` has different roots for Bun/Python (`apps/web`) vs Cargo (`.`, `apps/web`), so omit it.
    assert "mixed" not in lanes


# ---------------------------------------------------------------------------
# O1 & Polyglot scoping controls
# ---------------------------------------------------------------------------


@requires_cargo
def test_o1_cargo_only_lane_ignores_broken_bun_graph_and_skips_bun_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """O1 negative control + `*.test.ts` edit negative control + `ci-esta lanes --base` parity + Bun install skip."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(repo, "Cargo.toml", '[workspace]\nmembers = ["crates/core"]\nresolver = "2"\n')
    write(repo, "crates/core/Cargo.toml", '[package]\nname = "core"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "crates/core/src/lib.rs", "#[test] fn ok() { assert_eq!(1, 1); }\n")
    # Broken Bun graph under `apps/` (exact O1 shape: missing `../../dist/index.js`).
    write(repo, "apps/oxfmt/test/api/broken.test.ts", "import { x } from '../../dist/index.js';\nexport { x };\n")
    write(repo, "README.md", "# Docs\n")
    write(
        repo,
        ".github/ci-lanes.json",
        json.dumps(
            {
                "graph": {"module_roots": ["."], "test_roots": ["crates"]},
                "global_inputs": [],
                "lanes": {"rust": {"roots": ["crates", "apps"], "runners": ["cargo"]}},
            }
        ),
    )
    subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=repo, check=True, capture_output=True)
    base = commit(repo)

    # Cargo-only polyglot repo must not install Bun.
    assert bun_runtime.has_bun_tests(repo, Path(".github/ci-lanes.json")) is False

    # Provide a module-precision fake `cargo-selective` on PATH so Cargo ignores README.md and *.test.ts.
    fake_cs = _write_fake_cargo_selective_module_graph(tmp_path, repo)
    monkeypatch.setenv("PATH", f"{fake_cs.parent}{os.pathsep}{os.environ['PATH']}")

    # 1. O1: README.md edit with broken Bun graph and `runners: ["cargo"]` must NOT run `rust`.
    write(repo, "README.md", "# Updated docs\n")
    head_readme = commit(repo)
    resolved = resolve(repo, base, head_readme, repo / ".github/ci-lanes.json")
    result = plan_work(
        repo, resolved.config, base, head_readme, bun="no-such-bun", runner_roots=resolved.runner_roots
    )
    assert result.lanes == {"rust": False}, result.lane_reasons
    assert not any("Bun" in reason for reasons in result.lane_reasons.values() for reason in reasons)

    # `ci-esta lanes --base` must pass `runner_roots` and agree with `work_plan`.
    assert (
        lanes_main(
            [
                "--repo",
                str(repo),
                "--config",
                str(repo / ".github/ci-lanes.json"),
                "--base",
                base,
                "--head",
                head_readme,
                "--json",
            ]
        )
        == 0
    )
    lanes_report_payload = json.loads(capsys.readouterr().out)
    assert lanes_report_payload["plan"]["lanes"] == {"rust": False}

    # 2. Negative control: `*.test.ts` edit in a Cargo-only lane must NOT run `rust`.
    write(repo, "apps/oxfmt/test/api/broken.test.ts", "import { y } from '../../dist/index.js';\nexport { y };\n")
    head_ts = commit(repo)
    # Refresh fake cargo-selective snapshot for the new head commit.
    _write_fake_cargo_selective_module_graph(tmp_path, repo)
    result_ts = plan_work(
        repo, resolved.config, head_readme, head_ts, bun="no-such-bun", runner_roots=resolved.runner_roots
    )
    assert result_ts.lanes == {"rust": False}, result_ts.lane_reasons


@requires_cargo
@requires_bun
def test_unscoped_mixed_vitest_and_cargo_lane_still_gets_bun_reasons(tmp_path: Path, capsys) -> None:
    """Positive control: inferred mixed Vitest+Cargo lane (and unscoped lane) still gets Bun reasons."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        ".github/workflows/ci.yml",
        """\
on: [pull_request]
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{ steps.plan.outputs.lanes }}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
  mixed:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).mixed }}
    runs-on: ubuntu-latest
    steps:
      - run: vitest apps/web
      - run: cargo test --workspace
""",
    )
    write(repo, "Cargo.toml", '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "src/lib.rs", "#[test] fn ok() {}\n")
    write(repo, "package.json", '{"name": "demo", "private": true}\n')
    write(repo, "apps/web/util.ts", "export const x = 1;\n")
    write(
        repo,
        "apps/web/app.test.ts",
        "import { expect, test } from 'bun:test';\nimport { x } from './util';\ntest('ok', () => expect(x).toBe(1));\n",
    )
    subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=repo, check=True, capture_output=True)
    base = commit(repo)

    assert bun_runtime.has_bun_tests(repo) is True

    write(repo, "apps/web/util.ts", "export const x = 2;\n")
    head = commit(repo)
    assert work_plan_main(["--repo", str(repo), "--base", base, "--head", head]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["lanes"] == {"mixed": True}, payload["lane_reasons"]
    assert any("affected Bun test: apps/web/app.test.ts" in r for r in payload["lane_reasons"]["mixed"])


@requires_cargo
def test_python_test_under_dot_cargo_lane_triggers_unmapped_fallback(tmp_path: Path, capsys) -> None:
    """Positive control: a Python test under a `["."]` Cargo-only lane must still trigger unmapped fallback."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        ".github/workflows/ci.yml",
        """\
on: [pull_request]
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{ steps.plan.outputs.lanes }}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
  rust:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).rust }}
    runs-on: ubuntu-latest
    steps:
      - run: cargo test --workspace
""",
    )
    write(repo, "Cargo.toml", '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "src/lib.rs", "#[test] fn ok() {}\n")
    write(repo, "tests/test_py.py", "def test_py(): assert 1 == 1\n")
    subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=repo, check=True, capture_output=True)
    base = commit(repo)

    write(repo, "tests/test_py.py", "def test_py(): assert 2 == 2\n")
    head = commit(repo)
    assert work_plan_main(["--repo", str(repo), "--base", base, "--head", head]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["lanes"] == {"rust": True}
    assert "unmapped affected tests: tests/test_py.py" in payload["reason"]


# ---------------------------------------------------------------------------
# S3: Unmapped Cargo targets outside all roots + negative controls
# ---------------------------------------------------------------------------


@requires_cargo
def test_s3_unmapped_cargo_targets_and_cargo_env_never_run_python_lane(tmp_path: Path, capsys) -> None:
    """S3 positive control (edit & delete outside target) + negative control (`Cargo.toml` edit skips Python lane)."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        "Cargo.toml",
        '[workspace]\nmembers = ["crates/core", "crates/minifier"]\nresolver = "2"\n',
    )
    write(repo, "crates/core/Cargo.toml", '[package]\nname = "core"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "crates/core/src/lib.rs", "#[test] fn core_ok() {}\n")
    write(repo, "crates/minifier/Cargo.toml", '[package]\nname = "minifier"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "crates/minifier/src/lib.rs", "pub fn shrink() -> i32 { 1 }\n")
    write(repo, "crates/minifier/tests/minify.rs", "#[test] fn minify_ok() { assert_eq!(minifier::shrink(), 1); }\n")
    write(repo, "tests/test_py.py", "def test_py(): assert True\n")
    write(repo, ".gitignore", ".test-impact/\ntarget/\n")
    subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=repo, check=True, capture_output=True)
    base = commit(repo)

    # `rust` omits `crates/minifier`; `py` is an unscoped Python lane.
    config = LaneConfig(
        graph=ImpactConfig(module_roots=["."], test_roots=["tests"]),
        lanes={"rust": Lane(roots=["crates/core"]), "py": Lane(roots=["tests"])},
        global_inputs=["uv.lock"],
    )

    # 1. S3 edit: editing outside target runs `rust` with exact hint, NOT `py`.
    write(repo, "crates/minifier/tests/minify.rs", "#[test] fn minify_ok() { assert_eq!(minifier::shrink(), 2); }\n")
    head_edit = commit(repo)
    res_edit = plan_work(repo, config, base, head_edit)
    assert res_edit.lanes == {"rust": True, "py": False}, res_edit.lane_reasons
    assert any(
        "unmapped affected Cargo test: crates/minifier/tests/minify.rs; add its root to a lane" in r
        for r in res_edit.lane_reasons["rust"]
    ), res_edit.lane_reasons

    # 2. S3 delete: deleting outside target runs `rust`, NOT `py`.
    (repo / "crates/minifier/tests/minify.rs").unlink()
    head_del = commit(repo)
    res_del = plan_work(repo, config, head_edit, head_del)
    assert res_del.lanes == {"rust": True, "py": False}, res_del.lane_reasons
    assert any(
        "unmapped affected Cargo test: crates/minifier/tests/minify.rs; add its root to a lane" in r
        for r in res_del.lane_reasons["rust"]
    ), res_del.lane_reasons

    # 3. Negative control: `Cargo.toml` edit with an outside unit still runs `rust` and NEVER runs `py`!
    write(
        repo,
        "Cargo.toml",
        '[workspace]\nmembers = ["crates/core", "crates/minifier"]\nresolver = "2"\n# comment\n',
    )
    head_env = commit(repo)
    res_env = plan_work(repo, config, head_del, head_env)
    assert res_env.lanes == {"rust": True, "py": False}, res_env.lane_reasons
    assert any("rule cargo-environment: Cargo.toml" in r for r in res_env.lane_reasons["rust"])

    # 4. No claimants: Python-only lane config in a Cargo repo returns `{}` and emits `::notice` on stderr.
    py_only = LaneConfig(
        graph=ImpactConfig(module_roots=["."], test_roots=["tests"]),
        lanes={"py": Lane(roots=["tests"])},
        global_inputs=["uv.lock"],
    )
    capsys.readouterr()
    res_no_claimants = plan_work(repo, py_only, base, head_edit)
    captured = capsys.readouterr()
    assert res_no_claimants.lanes == {"py": False}
    assert captured.out == ""
    assert "::notice::" in captured.err
    assert "crates/core/src/lib.rs" in captured.err


@requires_bun
def test_bun_test_outside_all_roots_stays_ignored(tmp_path: Path) -> None:
    """Negative control: Bun tests outside every lane's roots stay ignored (`claimants=None`)."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(repo, "package.json", '{"name": "demo", "private": true}\n')
    write(repo, "tests/unit/a.test.ts", "import { expect, test } from 'bun:test';\ntest('a', () => expect(1).toBe(1));\n")
    write(repo, "extra/outside.test.ts", "import { expect, test } from 'bun:test';\ntest('x', () => expect(1).toBe(1));\n")
    base = commit(repo)

    config = LaneConfig(
        graph=ImpactConfig(module_roots=["."], test_roots=["tests"]),
        lanes={"unit": Lane(roots=["tests/unit"])},
        global_inputs=["uv.lock"],
    )
    write(repo, "extra/outside.test.ts", "import { expect, test } from 'bun:test';\ntest('x', () => expect(2).toBe(2));\n")
    head = commit(repo)
    res = plan_work(repo, config, base, head)
    assert res.lanes == {"unit": False}, res.lane_reasons


def test_repo_without_cargo_toml_starts_no_cargo_process(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Negative control: a repository without `Cargo.toml` must never invoke `cargo`."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(repo, "tests/test_py.py", "def test_py(): assert True\n")
    write(repo, "README.md", "# Docs\n")
    base = commit(repo)

    real_run = subprocess.run

    def guard_no_cargo(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and cmd and Path(str(cmd[0])).name == "cargo":
            raise AssertionError(f"Unexpected cargo invocation in non-Cargo repo: {cmd}")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", guard_no_cargo)
    write(repo, "README.md", "# Docs updated\n")
    head = commit(repo)
    config = LaneConfig(
        graph=ImpactConfig(module_roots=["."], test_roots=["tests"]),
        lanes={"py": Lane(roots=["tests"])},
        global_inputs=["uv.lock"],
    )
    res = plan_work(repo, config, base, head)
    assert res.lanes == {"py": False}


# ---------------------------------------------------------------------------
# S2: In-repo `[patch.*]`, `[replace]`, and `.cargo/config.toml` `paths`
# ---------------------------------------------------------------------------


@requires_cargo
@pytest.mark.parametrize("mechanism", ["manifest-patch", "manifest-replace", "config-patch", "config-paths"])
def test_s2_in_repo_patch_and_config_paths_select_member_in_package_precision(
    tmp_path: Path, mechanism: str
) -> None:
    """S2 positive control: `[patch.*]`, `[replace]`, and `.cargo/config.toml` `paths` wire patched crate into members."""
    repo = tmp_path / mechanism
    _init_git(repo)
    write(
        repo,
        "foo/Cargo.toml",
        '[package]\nname = "foo"\nversion = "1.0.0"\nedition = "2021"\n',
    )
    write(repo, "foo/src/lib.rs", "pub fn answer() -> i32 { 42 }\n")
    write(
        repo,
        "bar/Cargo.toml",
        '[package]\nname = "bar"\nversion = "0.1.0"\nedition = "2021"\n[dependencies]\nfoo = "1"\n',
    )
    write(repo, "bar/src/lib.rs", "#[test] fn uses_foo() { assert_eq!(foo::answer(), 42); }\n")

    root_toml = '[workspace]\nmembers = ["bar"]\nexclude = ["foo"]\nresolver = "2"\n'
    if mechanism == "manifest-patch":
        root_toml += '\n[patch.crates-io]\nfoo = { path = "foo" }\n'
    elif mechanism == "manifest-replace":
        root_toml += '\n[replace]\n"foo:1.0.0" = { path = "foo" }\n'
    elif mechanism == "config-patch":
        write(repo, ".cargo/config.toml", '[patch.crates-io]\nfoo = { path = "foo" }\n')
    elif mechanism == "config-paths":
        write(repo, ".cargo/config.toml", 'paths = ["foo"]\n')
    write(repo, "Cargo.toml", root_toml)
    commit(repo)

    ws = load_workspace(repo)
    assert "foo" in ws.packages
    assert "foo" in ws.packages["bar"].normal_deps
    assert "foo" in ws.packages["bar"].build_deps
    assert "foo" not in ws.packages["foo"].normal_deps

    # Edit `foo/src/lib.rs` and verify package precision selects `bar`!
    write(repo, "foo/src/lib.rs", "pub fn answer() -> i32 { 99 }\n")
    commit(repo)
    reasons = cargo_lane_reasons(
        repo,
        {"rust": Lane(roots=["bar"])},
        {"foo/src/lib.rs"},
        selector="package",
        claimants={"rust"},
    )
    assert "rust" in reasons
    assert any("affected Cargo test: bar/src/lib.rs (depends on foo/src/lib.rs)" in r for r in reasons["rust"]), reasons


@requires_cargo
def test_s2_patch_of_workspace_member_adds_to_other_members_only(tmp_path: Path) -> None:
    """A patched crate that is already a workspace member becomes a dep of other members, never itself."""
    repo = tmp_path / "ws-member-patch"
    _init_git(repo)
    write(
        repo,
        "Cargo.toml",
        '[workspace]\nmembers = ["foo", "bar"]\nresolver = "2"\n\n[patch.crates-io]\nfoo = { path = "foo" }\n',
    )
    write(repo, "foo/Cargo.toml", '[package]\nname = "foo"\nversion = "1.0.0"\nedition = "2021"\n')
    write(repo, "foo/src/lib.rs", "pub fn val() -> i32 { 1 }\n")
    write(
        repo,
        "bar/Cargo.toml",
        '[package]\nname = "bar"\nversion = "0.1.0"\nedition = "2021"\n[dependencies]\nfoo = "1"\n',
    )
    write(repo, "bar/src/lib.rs", "#[test] fn ok() { assert_eq!(foo::val(), 1); }\n")
    commit(repo)

    ws = load_workspace(repo)
    assert "foo" in ws.packages["bar"].normal_deps
    assert "foo" in ws.packages["bar"].build_deps
    assert "foo" not in ws.packages["foo"].normal_deps


@requires_cargo
def test_extends_workflow_with_cargo_runners_keeps_explicit_inputs_and_excludes_cargo_test_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End-to-end oxc-style extending lane file: `runners: ['cargo']` + `inputs` + Python lane isolation."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        ".github/workflows/ci.yml",
        """\
on: [pull_request]
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{ steps.plan.outputs.lanes }}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
        with:
          config: .github/ci-lanes.json
  py:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).py }}
    runs-on: ubuntu-latest
    steps:
      - run: pytest tests/py
  rust:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).rust }}
    runs-on: ubuntu-latest
    steps:
      - run: cargo test --workspace
""",
    )
    write(repo, "Cargo.toml", '[workspace]\nmembers = ["crates/core"]\nresolver = "2"\n')
    write(repo, "crates/core/Cargo.toml", '[package]\nname = "core"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "crates/core/src/lib.rs", "#[test] fn ok() {}\n")
    write(repo, "tests/py/test_ok.py", "def test_ok(): assert True\n")
    write(repo, ".node-version", "22\n")
    write(repo, "README.md", "# Docs\n")
    write(
        repo,
        ".github/ci-lanes.json",
        json.dumps(
            {
                "extends": "workflow",
                "lanes": {
                    "rust": {
                        "roots": ["."],
                        "runners": ["cargo"],
                        "inputs": [".node-version"],
                    }
                },
            }
        ),
    )
    subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=repo, check=True, capture_output=True)
    base = commit(repo)

    resolved = resolve(repo, base, base, repo / ".github/ci-lanes.json")
    assert resolved.config.graph.test_roots == ["tests/py"]
    assert resolved.runner_roots["rust"] == {LaneRunner.CARGO: ["."]}

    fake_cs = _write_fake_cargo_selective_module_graph(tmp_path, repo)
    monkeypatch.setenv("PATH", f"{fake_cs.parent}{os.pathsep}{os.environ['PATH']}")

    # Explicit `inputs` on a Cargo-only lane must still admit `rust` via `pytest_selective.plan`.
    write(repo, ".node-version", "24\n")
    head_node = commit(repo)
    res_node = plan_work(
        repo, resolved.config, base, head_node, rules=resolved.rules, runner_roots=resolved.runner_roots
    )
    assert res_node.lanes == {"py": False, "rust": True}, res_node.lane_reasons
    assert any("explicit input: .node-version" in r for r in res_node.lane_reasons["rust"])

    # README.md edit selects neither lane.
    write(repo, "README.md", "# Updated\n")
    head_docs = commit(repo)
    _write_fake_cargo_selective_module_graph(tmp_path, repo)
    res_docs = plan_work(
        repo, resolved.config, head_node, head_docs, rules=resolved.rules, runner_roots=resolved.runner_roots
    )
    assert res_docs.lanes == {"py": False, "rust": False}, res_docs.lane_reasons


@requires_cargo
def test_multi_lane_cargo_outside_target_runs_all_cargo_claimants_only(tmp_path: Path) -> None:
    """Multi-lane Cargo repo: outside target runs every Cargo lane, never an explicit Python lane."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        "Cargo.toml",
        '[workspace]\nmembers = ["crates/a", "crates/b", "crates/orphan"]\nresolver = "2"\n',
    )
    for crate in ("a", "b", "orphan"):
        write(repo, f"crates/{crate}/Cargo.toml", f'[package]\nname = "{crate}"\nversion = "0.1.0"\nedition = "2021"\n')
        write(repo, f"crates/{crate}/src/lib.rs", f"#[test] fn {crate}_ok() {{}}\n")
    write(repo, "tests/test_py.py", "def test_py(): assert True\n")
    subprocess.run(["cargo", "generate-lockfile", "--offline"], cwd=repo, check=True, capture_output=True)
    base = commit(repo)

    write(repo, "crates/orphan/src/lib.rs", "#[test] fn orphan_ok() { assert_eq!(1, 1); }\n")
    head = commit(repo)
    config = LaneConfig(
        graph=ImpactConfig(module_roots=["."], test_roots=["tests"]),
        lanes={
            "rust_a": Lane(roots=["crates/a"]),
            "rust_b": Lane(roots=["crates/b"]),
            "py": Lane(roots=["tests"]),
        },
        global_inputs=["uv.lock"],
    )
    res = plan_work(
        repo,
        config,
        base,
        head,
        runner_roots={
            "rust_a": {LaneRunner.CARGO: ["crates/a"]},
            "rust_b": {LaneRunner.CARGO: ["crates/b"]},
            "py": {LaneRunner.PYTHON: ["tests"]},
        },
    )
    assert res.lanes == {"rust_a": True, "rust_b": True, "py": False}, res.lane_reasons
    for lane in ("rust_a", "rust_b"):
        assert any(
            "unmapped affected Cargo test: crates/orphan/src/lib.rs; add its root to a lane" in r
            for r in res.lane_reasons[lane]
        )


# ---------------------------------------------------------------------------
# Round 1 review regressions
# ---------------------------------------------------------------------------


@requires_cargo
def test_r1_metadata_failure_still_falls_back_for_unscoped_just_test_lane(tmp_path: Path, capsys) -> None:
    """Architect R1 #1: `cargo metadata` failure with an unscoped `just test` lane must fall back (not skip)."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        ".github/workflows/ci.yml",
        """\
on: [pull_request]
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{ steps.plan.outputs.lanes }}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
  rust:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).rust }}
    runs-on: ubuntu-latest
    steps:
      - run: just test
""",
    )
    write(repo, "Cargo.toml", '[workspace]\nmembers = ["a", "b"]\nresolver = "2"\n')
    write(repo, "a/Cargo.toml", '[package]\nname = "a"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "a/src/lib.rs", "#[test] fn a_ok() {}\n")
    write(repo, "b/Cargo.toml", '[package]\nname = "b"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "b/src/lib.rs", "#[test] fn b_ok() {}\n")
    base = commit(repo)

    # Delete b/Cargo.toml while b remains in [workspace].members so `cargo metadata` fails.
    (repo / "b/Cargo.toml").unlink()
    head = commit(repo)
    assert work_plan_main(["--repo", str(repo), "--base", base, "--head", head]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["lanes"] == {"rust": True}, payload["lane_reasons"]
    assert any("Cargo dependency graph unavailable" in r for r in payload["lane_reasons"]["rust"])


@requires_cargo
@pytest.mark.parametrize(
    ("manifest_dir", "step_yaml"),
    [
        ("tools/rust/api", "      - working-directory: tools/rust/api\n        run: cargo test"),
        ("apps/d/src-tauri", "      - run: cargo test --manifest-path apps/d/src-tauri/Cargo.toml"),
    ],
)
def test_r1_deep_nested_manifest_beyond_depth_two_selects_rust_lane(
    tmp_path: Path, capsys, manifest_dir: str, step_yaml: str
) -> None:
    """GV R1 #1 & Architect R1 #2: deep nested Cargo manifests (> depth 2) are discovered and planned."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        ".github/workflows/ci.yml",
        f"""\
on: [pull_request]
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{{{ steps.plan.outputs.lanes }}}}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
  rust:
    needs: plan
    if: ${{{{ fromJSON(needs.plan.outputs.lanes).rust }}}}
    runs-on: ubuntu-latest
    steps:
{step_yaml}
""",
    )
    write(repo, f"{manifest_dir}/Cargo.toml", '[package]\nname = "deep"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, f"{manifest_dir}/src/lib.rs", "#[test] fn ok() { assert_eq!(1, 1); }\n")
    base = commit(repo)

    resolved = infer(repo, base, base)
    assert resolved.runner_roots["rust"] == {LaneRunner.CARGO: [manifest_dir]}

    write(repo, f"{manifest_dir}/src/lib.rs", "#[test] fn ok() { assert_eq!(1, 2); }\n")
    head = commit(repo)
    assert work_plan_main(["--repo", str(repo), "--base", base, "--head", head]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["lanes"] == {"rust": True}, payload["lane_reasons"]
    assert any(f"affected Cargo test: {manifest_dir}/src/lib.rs" in r for r in payload["lane_reasons"]["rust"])

    # Explicit lane file with `runners: ["cargo"]` and deep root also selects the lane.
    cfg = tmp_path / "lanes.json"
    cfg.write_text(
        json.dumps(
            {
                "graph": {"module_roots": ["."], "test_roots": ["tests"]},
                "global_inputs": [],
                "lanes": {"rust": {"roots": [manifest_dir], "runners": ["cargo"]}},
            }
        ),
        encoding="utf-8",
    )
    assert work_plan_main(["--repo", str(repo), "--config", str(cfg), "--base", base, "--head", head]) == 0
    payload_cfg = json.loads(capsys.readouterr().out)
    assert payload_cfg["lanes"] == {"rust": True}, payload_cfg["lane_reasons"]


@requires_cargo
def test_r1_deleting_last_cargo_manifest_runs_cargo_lane(tmp_path: Path, capsys) -> None:
    """GV R1 #1: deleting the sole `Cargo.toml` must fall back and run Cargo lanes, never skip."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        ".github/workflows/ci.yml",
        """\
on: [pull_request]
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{ steps.plan.outputs.lanes }}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
  rust:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).rust }}
    runs-on: ubuntu-latest
    steps:
      - run: cargo test --workspace
""",
    )
    write(repo, "Cargo.toml", '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "src/lib.rs", "#[test] fn ok() {}\n")
    base = commit(repo)

    (repo / "Cargo.toml").unlink()
    head = commit(repo)
    assert work_plan_main(["--repo", str(repo), "--base", base, "--head", head]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["lanes"] == {"rust": True}, payload["lane_reasons"]
    assert any("Cargo manifest deleted" in r for r in payload["lane_reasons"]["rust"])


@requires_cargo
def test_r1_excluded_nested_workspace_selects_its_lane_at_module_precision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """GV R1 #1 & Architect R1 #2: virtual root with `exclude = ["fuzz"]` plans `fuzz` lane on `fuzz/src/lib.rs` edit."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        ".github/workflows/ci.yml",
        """\
on: [pull_request]
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{ steps.plan.outputs.lanes }}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
  rust:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).rust }}
    runs-on: ubuntu-latest
    steps:
      - run: cargo test --workspace
  fuzz:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).fuzz }}
    runs-on: ubuntu-latest
    steps:
      - run: cargo test --manifest-path fuzz/Cargo.toml
""",
    )
    write(repo, "Cargo.toml", '[workspace]\nmembers = ["crates/core"]\nexclude = ["fuzz"]\nresolver = "2"\n')
    write(repo, "crates/core/Cargo.toml", '[package]\nname = "core"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "crates/core/src/lib.rs", "#[test] fn core_ok() {}\n")
    write(repo, "fuzz/Cargo.toml", '[package]\nname = "fuzz"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "fuzz/src/lib.rs", "#[test] fn fuzz_ok() { assert_eq!(1, 1); }\n")
    base = commit(repo)

    resolved = infer(repo, base, base)
    assert resolved.runner_roots["rust"] == {LaneRunner.CARGO: ["."]}
    assert resolved.runner_roots["fuzz"] == {LaneRunner.CARGO: ["fuzz"]}

    # Fake cargo-selective returning module-precision graph per --manifest-path (exact cargo-selective 0.1.0 behavior).
    ws_root = load_workspace(repo, manifest_path="Cargo.toml")
    ws_fuzz = load_workspace(repo, manifest_path="fuzz/Cargo.toml")
    files = set(subprocess.check_output(["git", "ls-files"], cwd=repo, text=True).splitlines())
    root_json = tmp_path / "root-graph.json"
    fuzz_json = tmp_path / "fuzz-graph.json"
    root_json.write_text(
        package_graph(ws_root, files).model_copy(update={"precision": "module"}).model_dump_json(),
        encoding="utf-8",
    )
    fuzz_json.write_text(
        package_graph(ws_fuzz, files).model_copy(update={"precision": "module"}).model_dump_json(),
        encoding="utf-8",
    )
    fake_bin = tmp_path / "bin" / "cargo-selective"
    fake_bin.parent.mkdir(parents=True, exist_ok=True)
    fake_bin.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        f'  *fuzz/Cargo.toml*) cat "{fuzz_json}" ;;\n'
        f'  *) cat "{root_json}" ;;\n'
        "esac\n",
        encoding="utf-8",
    )
    fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{fake_bin.parent}{os.pathsep}{os.environ['PATH']}")

    write(repo, "fuzz/src/lib.rs", "#[test] fn fuzz_ok() { assert_eq!(1, 2); }\n")
    head = commit(repo)
    assert work_plan_main(["--repo", str(repo), "--base", base, "--head", head]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["lanes"]["fuzz"] is True, payload["lane_reasons"]
    assert any("affected Cargo test: fuzz/src/lib.rs" in r for r in payload["lane_reasons"]["fuzz"])


@requires_cargo
def test_r1_deleted_custom_target_outside_lane_runs_cargo_only(tmp_path: Path) -> None:
    """GV R1 #2: deleting a sole custom `[[test]] path = "unowned/special.rs"` outside roots runs Cargo, not Python."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        "Cargo.toml",
        '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n\n'
        '[[test]]\nname = "owned_t"\npath = "owned/t.rs"\n\n'
        '[[test]]\nname = "special"\npath = "unowned/special.rs"\n',
    )
    write(repo, "src/lib.rs", "pub fn val() -> i32 { 1 }\n")
    write(repo, "owned/t.rs", "#[test] fn owned_ok() { assert_eq!(demo::val(), 1); }\n")
    write(repo, "unowned/special.rs", "#[test] fn special_ok() { assert_eq!(demo::val(), 1); }\n")
    write(repo, "tests/test_py.py", "def test_py(): assert True\n")
    base = commit(repo)

    (repo / "unowned/special.rs").unlink()
    head = commit(repo)
    config = LaneConfig(
        graph=ImpactConfig(module_roots=["."], test_roots=["tests"]),
        lanes={"rust": Lane(roots=["owned"]), "py": Lane(roots=["tests"])},
        global_inputs=["uv.lock"],
    )
    res = plan_work(
        repo,
        config,
        base,
        head,
        runner_roots={"rust": {LaneRunner.CARGO: ["owned"]}, "py": {LaneRunner.PYTHON: ["tests"]}},
    )
    assert res.lanes == {"rust": True, "py": False}, res.lane_reasons
    assert any(
        "unmapped affected Cargo test: unowned/special.rs; add its root to a lane" in r
        for r in res.lane_reasons["rust"]
    )


@requires_cargo
def test_r1_duplicate_patch_versions_preserve_both_sources(tmp_path: Path) -> None:
    """GV R1 #3: two patched versions of `foo` under different aliases must both stay wired to every member."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        "Cargo.toml",
        '[package]\nname = "root"\nversion = "0.1.0"\nedition = "2021"\n\n'
        '[workspace]\nmembers = ["app"]\nexclude = ["patches/foo-v1", "patches/foo-v2"]\nresolver = "2"\n\n'
        '[patch.crates-io]\n'
        'foo-v1 = { package = "foo", path = "patches/foo-v1" }\n'
        'foo-v2 = { package = "foo", path = "patches/foo-v2" }\n',
    )
    write(repo, "src/lib.rs", "#[test] fn root_ok() {}\n")
    write(
        repo,
        "app/Cargo.toml",
        '[package]\nname = "app"\nversion = "0.1.0"\nedition = "2021"\n[dependencies]\nfoo = "1"\n',
    )
    write(repo, "app/src/lib.rs", "#[test] fn app_ok() { assert_eq!(foo::ver(), 1); }\n")
    write(repo, "patches/foo-v1/Cargo.toml", '[package]\nname = "foo"\nversion = "1.0.0"\nedition = "2021"\n')
    write(repo, "patches/foo-v1/src/lib.rs", "pub fn ver() -> i32 { 1 }\n")
    write(repo, "patches/foo-v2/Cargo.toml", '[package]\nname = "foo"\nversion = "2.0.0"\nedition = "2021"\n')
    write(repo, "patches/foo-v2/src/lib.rs", "pub fn ver() -> i32 { 2 }\n")
    commit(repo)

    ws = load_workspace(repo)
    patch_roots = {pkg.package_root for pkg in ws.packages.values()}
    assert {"patches/foo-v1", "patches/foo-v2"} <= patch_roots

    # Editing ONLY v1 must select BOTH `root` and `app` lanes!
    write(repo, "patches/foo-v1/src/lib.rs", "pub fn ver() -> i32 { 99 }\n")
    commit(repo)
    reasons = cargo_lane_reasons(
        repo,
        {"root": Lane(roots=["src"]), "app": Lane(roots=["app"])},
        {"patches/foo-v1/src/lib.rs"},
        selector="package",
        claimants={"root", "app"},
    )
    assert any("affected Cargo test: app/src/lib.rs (depends on patches/foo-v1/src/lib.rs)" in r for r in reasons["app"])
    assert any("affected Cargo test: src/lib.rs (depends on patches/foo-v1/src/lib.rs)" in r for r in reasons["root"])


@requires_cargo
def test_r1_member_dir_cargo_config_and_legacy_project_table_and_broken_patch_fallback(tmp_path: Path) -> None:
    """GV R1 #4: `app/.cargo/config.toml`, legacy `[project]` manifest, and broken in-repo patch path fallback."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(repo, "Cargo.toml", '[workspace]\nmembers = ["app"]\nexclude = ["patches/foo"]\nresolver = "2"\n')
    write(
        repo,
        "app/Cargo.toml",
        '[package]\nname = "app"\nversion = "0.1.0"\nedition = "2021"\n[dependencies]\nfoo = "1"\n',
    )
    write(repo, "app/src/lib.rs", "#[test] fn app_ok() { assert_eq!(foo::val(), 1); }\n")
    write(repo, "app/.cargo/config.toml", '[patch.crates-io]\nfoo = { path = "../patches/foo" }\n')
    # Legacy `[project]` table (valid Cargo manifest syntax).
    write(repo, "patches/foo/Cargo.toml", '[project]\nname = "foo"\nversion = "1.0.0"\nedition = "2021"\n')
    write(repo, "patches/foo/src/lib.rs", "pub fn val() -> i32 { 1 }\n")
    commit(repo)

    ws = load_workspace(repo)
    assert "foo" in ws.packages["app"].normal_deps
    write(repo, "patches/foo/src/lib.rs", "pub fn val() -> i32 { 2 }\n")
    commit(repo)
    reasons = cargo_lane_reasons(
        repo,
        {"app": Lane(roots=["app"])},
        {"patches/foo/src/lib.rs"},
        selector="package",
        claimants={"app"},
    )
    assert any("affected Cargo test: app/src/lib.rs (depends on patches/foo/src/lib.rs)" in r for r in reasons["app"])

    # Broken in-repo patch path must fail closed (never silently drop the override).
    write(repo, "app/.cargo/config.toml", '[patch.crates-io]\nfoo = { path = "../patches/missing" }\n')
    commit(repo)
    with pytest.raises(ValueError, match="no Cargo.toml"):
        load_workspace(repo)
    fallback = cargo_lane_reasons(
        repo,
        {"app": Lane(roots=["app"])},
        {"patches/foo/src/lib.rs"},
        selector="package",
        claimants={"app"},
    )
    assert any("Cargo dependency graph unavailable" in r for r in fallback["app"])


@requires_cargo
def test_r1_matrix_toolchain_preflags_and_multiline_cargo_commands(tmp_path: Path, capsys) -> None:
    """Architect R1 #3 & #5: `cargo +${{ matrix.rust }} test`, `cargo --locked test`, and multiline `cargo hack`."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        ".github/workflows/ci.yml",
        """\
on: [pull_request]
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{ steps.plan.outputs.lanes }}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
  matrix_rust:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).matrix_rust }}
    runs-on: ubuntu-latest
    steps:
      - run: cargo +${{ matrix.rust }} test --workspace
  locked_rust:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).locked_rust }}
    runs-on: ubuntu-latest
    steps:
      - run: cargo --locked -q test
  hack_rust:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).hack_rust }}
    runs-on: ubuntu-latest
    steps:
      - run: |
          cargo hack --feature-powerset \\
            test
  miri_rust:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).miri_rust }}
    runs-on: ubuntu-latest
    steps:
      - run: cargo +nightly miri test
""",
    )
    write(repo, "Cargo.toml", '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "src/lib.rs", "#[test] fn ok() { assert_eq!(1, 1); }\n")
    base = commit(repo)

    assert cargo_command_lanes(WorkflowGraph(repo, base)) == {"matrix_rust", "locked_rust", "hack_rust", "miri_rust"}

    write(repo, "src/lib.rs", "#[test] fn ok() { assert_eq!(1, 2); }\n")
    head = commit(repo)
    assert work_plan_main(["--repo", str(repo), "--base", base, "--head", head]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["lanes"] == {"matrix_rust": True, "locked_rust": True, "hack_rust": True, "miri_rust": True}


@requires_cargo
def test_r1_deleted_outside_target_does_not_hide_affected_inside_unclaimed_target(tmp_path: Path) -> None:
    """Architect R1 #4: deleting an outside target while editing an inside-unclaimed target runs BOTH lanes."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(repo, "Cargo.toml", '[workspace]\nmembers = ["a", "b", "owned"]\nresolver = "2"\n')
    for crate in ("a", "b", "owned"):
        write(repo, f"{crate}/Cargo.toml", f'[package]\nname = "{crate}"\nversion = "0.1.0"\nedition = "2021"\n')
        write(repo, f"{crate}/src/lib.rs", f"#[test] fn {crate}_ok() {{}}\n")
    write(repo, "b/tests/z.rs", "#[test] fn z_ok() {}\n")
    write(repo, ".gitignore", ".test-impact/\ntarget/\n")
    base = commit(repo)

    config = LaneConfig(
        graph=ImpactConfig(module_roots=["."], test_roots=["tests"]),
        lanes={
            "other": Lane(roots=["a"], exclude_patterns=["a/src/*"]),
            "rust": Lane(roots=["owned"]),
        },
        global_inputs=["uv.lock"],
    )

    # 1. Edit inside-unclaimed `a/src/lib.rs` AND delete outside `b/tests/z.rs`: BOTH `other` and `rust` must run.
    write(repo, "a/src/lib.rs", "#[test] fn a_ok() { assert_eq!(1, 1); }\n")
    (repo / "b/tests/z.rs").unlink()
    head_both = commit(repo)
    res_both = plan_work(repo, config, base, head_both)
    assert res_both.lanes == {"other": True, "rust": True}, res_both.lane_reasons
    assert any("unmapped affected Cargo test: a/src/lib.rs" in r for r in res_both.lane_reasons["other"])

    # 2. Negative companion: delete ONLY outside `b/tests/z.rs` (no edit to `a/src/lib.rs`) -> ONLY `rust` runs.
    write(repo, "b/tests/z.rs", "#[test] fn z_ok() {}\n")
    base2 = commit(repo)
    (repo / "b/tests/z.rs").unlink()
    head_outside_only = commit(repo)
    res_outside = plan_work(repo, config, base2, head_outside_only)
    assert res_outside.lanes == {"other": False, "rust": True}, res_outside.lane_reasons
    assert any(
        "unmapped affected Cargo test: b/tests/z.rs; add its root to a lane" in r
        for r in res_outside.lane_reasons["rust"]
    )


# ---------------------------------------------------------------------------
# Round 2 review regressions
# ---------------------------------------------------------------------------


def _write_multi_manifest_fake_cargo_selective(
    tmp_path: Path, repo: Path, manifests: list[str]
) -> Path:
    """Create a fake `cargo-selective` serving a real module-precision graph per `--manifest-path`."""
    files = set(subprocess.check_output(["git", "ls-files"], cwd=repo, text=True).splitlines())
    cases: list[str] = []
    default_json: Path | None = None
    for index, manifest in enumerate(manifests):
        ws = load_workspace(repo, manifest_path=manifest)
        raw = package_graph(ws, files)
        # Real `cargo-selective` module graphs connect targets only to Rust sources / package nodes,
        # never to unrelated root files like README.md or Python tests.
        module_edges = {
            node: [
                dep
                for dep in deps
                if dep.startswith("package:") or dep.endswith(".rs") or dep.endswith("Cargo.toml")
            ]
            for node, deps in raw.edges.items()
        }
        out = tmp_path / f"graph-{index}.json"
        out.write_text(
            raw.model_copy(update={"precision": "module", "edges": module_edges}).model_dump_json(),
            encoding="utf-8",
        )
        if manifest == "Cargo.toml":
            default_json = out
        else:
            cases.append(f'  *{manifest}*) cat "{out}" ;;')
    assert default_json is not None
    fake_bin = tmp_path / "bin" / "cargo-selective"
    fake_bin.parent.mkdir(parents=True, exist_ok=True)
    case_body = "\n".join([*cases, f'  *) cat "{default_json}" ;;'])
    fake_bin.write_text(f'#!/bin/sh\ncase "$*" in\n{case_body}\nesac\n', encoding="utf-8")
    fake_bin.chmod(fake_bin.stat().st_mode | stat.S_IXUSR)
    return fake_bin


@requires_cargo
@pytest.mark.parametrize("precision", ["package", "module"])
def test_r2_excluded_path_dep_selects_both_root_and_excluded_lanes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, precision: str
) -> None:
    """GV R2 #1: root excludes `fuzz` while member `core` path-depends on it -> editing `fuzz` runs BOTH lanes."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        ".github/workflows/ci.yml",
        """\
on: [pull_request]
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{ steps.plan.outputs.lanes }}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
  rust:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).rust }}
    runs-on: ubuntu-latest
    steps:
      - run: cargo test --workspace
  fuzz:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).fuzz }}
    runs-on: ubuntu-latest
    steps:
      - run: cargo test --manifest-path fuzz/Cargo.toml
""",
    )
    write(repo, "Cargo.toml", '[workspace]\nmembers = ["crates/core"]\nexclude = ["fuzz"]\nresolver = "2"\n')
    write(
        repo,
        "crates/core/Cargo.toml",
        '[package]\nname = "core"\nversion = "0.1.0"\nedition = "2021"\n[dependencies]\nfuzz = { path = "../../fuzz" }\n',
    )
    write(repo, "crates/core/src/lib.rs", "#[test] fn core_ok() { assert_eq!(fuzz::val(), 1); }\n")
    write(repo, "fuzz/Cargo.toml", '[package]\nname = "fuzz"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "fuzz/src/lib.rs", "pub fn val() -> i32 { 1 }\n#[test] fn fuzz_ok() { assert_eq!(val(), 1); }\n")
    write(repo, ".gitignore", ".test-impact/\ntarget/\n")
    base = commit(repo)

    if precision == "module":
        fake = _write_multi_manifest_fake_cargo_selective(tmp_path, repo, ["Cargo.toml", "fuzz/Cargo.toml"])
        monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")

    write(repo, "fuzz/src/lib.rs", "pub fn val() -> i32 { 2 }\n#[test] fn fuzz_ok() { assert_eq!(val(), 2); }\n")
    head = commit(repo)
    assert work_plan_main(["--repo", str(repo), "--base", base, "--head", head]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["lanes"] == {"fuzz": True, "rust": True}, payload["lane_reasons"]
    assert any("affected Cargo test: fuzz/src/lib.rs" in r for r in payload["lane_reasons"]["fuzz"])


@requires_cargo
@pytest.mark.parametrize("precision", ["package", "module"])
def test_r2_doubly_excluded_nested_workspace_selects_its_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, precision: str
) -> None:
    """GV R2 #2: root excludes `tools`, `tools` excludes `fuzz` -> editing `tools/fuzz/src/lib.rs` selects `fuzz`."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        ".github/workflows/ci.yml",
        """\
on: [pull_request]
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{ steps.plan.outputs.lanes }}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
  rust:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).rust }}
    runs-on: ubuntu-latest
    steps:
      - run: cargo test --workspace
  fuzz:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).fuzz }}
    runs-on: ubuntu-latest
    steps:
      - run: cargo test --manifest-path tools/fuzz/Cargo.toml
""",
    )
    write(repo, "Cargo.toml", '[workspace]\nmembers = ["crates/core"]\nexclude = ["tools"]\nresolver = "2"\n')
    write(repo, "crates/core/Cargo.toml", '[package]\nname = "core"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "crates/core/src/lib.rs", "#[test] fn core_ok() {}\n")
    write(repo, "tools/Cargo.toml", '[workspace]\nmembers = ["helper"]\nexclude = ["fuzz"]\nresolver = "2"\n')
    write(repo, "tools/helper/Cargo.toml", '[package]\nname = "helper"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "tools/helper/src/lib.rs", "#[test] fn helper_ok() {}\n")
    write(repo, "tools/fuzz/Cargo.toml", '[package]\nname = "fuzz"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "tools/fuzz/src/lib.rs", "#[test] fn fuzz_ok() { assert_eq!(1, 1); }\n")
    write(repo, ".gitignore", ".test-impact/\ntarget/\n")
    base = commit(repo)

    if precision == "module":
        fake = _write_multi_manifest_fake_cargo_selective(tmp_path, repo, ["Cargo.toml", "tools/fuzz/Cargo.toml"])
        monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")

    write(repo, "tools/fuzz/src/lib.rs", "#[test] fn fuzz_ok() { assert_eq!(1, 2); }\n")
    head = commit(repo)
    assert work_plan_main(["--repo", str(repo), "--base", base, "--head", head]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["lanes"]["fuzz"] is True, payload["lane_reasons"]
    assert any("affected Cargo test: tools/fuzz/src/lib.rs" in r for r in payload["lane_reasons"]["fuzz"])


@requires_cargo
def test_r2_excluded_workspace_outside_configured_roots_selects_invoking_lane(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """GV R2 #3 & Architect R2 #1: `--manifest-path fuzz/Cargo.toml` outside `roots` runs lane on `fuzz` edit, not README."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        ".github/workflows/ci.yml",
        """\
on: [pull_request]
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{ steps.plan.outputs.lanes }}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
        with:
          config: .github/ci-lanes.json
  core:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).core }}
    runs-on: ubuntu-latest
    steps:
      - run: cargo test -p core
  other:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).other }}
    runs-on: ubuntu-latest
    steps:
      - run: cargo test -p other
      - run: cargo test --manifest-path fuzz/Cargo.toml
""",
    )
    write(repo, "Cargo.toml", '[workspace]\nmembers = ["core", "other"]\nexclude = ["fuzz"]\nresolver = "2"\n')
    write(repo, "core/Cargo.toml", '[package]\nname = "core"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "core/src/lib.rs", "#[test] fn core_ok() {}\n")
    write(repo, "other/Cargo.toml", '[package]\nname = "other"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "other/src/lib.rs", "#[test] fn other_ok() {}\n")
    write(repo, "fuzz/Cargo.toml", '[package]\nname = "fuzz"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "fuzz/src/lib.rs", "#[test] fn fuzz_ok() { assert_eq!(1, 1); }\n")
    write(repo, "README.md", "# Docs\n")
    write(repo, ".gitignore", ".test-impact/\ntarget/\n")
    write(
        repo,
        ".github/ci-lanes.json",
        json.dumps(
            {
                "extends": "workflow",
                "lanes": {
                    "core": {"roots": ["core"], "runners": ["cargo"]},
                    "other": {"roots": ["other"], "runners": ["cargo"]},
                },
            }
        ),
    )
    base = commit(repo)

    fake = _write_multi_manifest_fake_cargo_selective(tmp_path, repo, ["Cargo.toml", "fuzz/Cargo.toml"])
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")

    # 1. Editing excluded `fuzz/src/lib.rs` selects `other` (which runs `--manifest-path fuzz/Cargo.toml`).
    write(repo, "fuzz/src/lib.rs", "#[test] fn fuzz_ok() { assert_eq!(1, 2); }\n")
    head_fuzz = commit(repo)
    assert (
        work_plan_main(["--repo", str(repo), "--config", str(repo / ".github/ci-lanes.json"), "--base", base, "--head", head_fuzz])
        == 0
    )
    payload_fuzz = json.loads(capsys.readouterr().out)
    assert payload_fuzz["lanes"] == {"core": False, "other": True}, payload_fuzz["lane_reasons"]
    assert any("unmapped affected Cargo test: fuzz/src/lib.rs; add its root to a lane" in r for r in payload_fuzz["lane_reasons"]["other"])

    # 2. README.md edit still selects neither lane at module precision.
    write(repo, "README.md", "# Updated\n")
    head_readme = commit(repo)
    assert (
        work_plan_main(
            ["--repo", str(repo), "--config", str(repo / ".github/ci-lanes.json"), "--base", head_fuzz, "--head", head_readme]
        )
        == 0
    )
    payload_readme = json.loads(capsys.readouterr().out)
    assert payload_readme["lanes"] == {"core": False, "other": False}, payload_readme["lane_reasons"]


@requires_cargo
@pytest.mark.parametrize("excluded_fixture", [False, True])
def test_r2_fixture_cargo_toml_under_cargo_roots_does_not_run_on_readme(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, excluded_fixture: bool
) -> None:
    """Architect R2 #2 rows 1-2: test fixture `Cargo.toml` under `crates/` must not run `rust` on README/unrelated edits."""
    repo = tmp_path / "repo"
    _init_git(repo)
    exclude_line = 'exclude = ["crates/core/tests/fixtures/x"]\n' if excluded_fixture else ""
    write(repo, "Cargo.toml", f'[workspace]\nmembers = ["crates/core"]\n{exclude_line}resolver = "2"\n')
    write(repo, "crates/core/Cargo.toml", '[package]\nname = "core"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "crates/core/src/lib.rs", "#[test] fn core_ok() {}\n")
    # Fixture crate inside tests/fixtures (no Cargo.lock, neither member nor invoked by CI).
    write(repo, "crates/core/tests/fixtures/x/Cargo.toml", '[package]\nname = "fx"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "crates/core/tests/fixtures/x/src/lib.rs", "#[test] fn fx_ok() {}\n")
    write(repo, "src/app.py", "X = 1\n")
    write(repo, "README.md", "# Docs\n")
    write(repo, ".gitignore", ".test-impact/\ntarget/\n")
    write(
        repo,
        ".github/ci-lanes.json",
        json.dumps(
            {
                "graph": {"module_roots": ["."], "test_roots": ["tests"]},
                "global_inputs": [],
                "lanes": {"rust": {"roots": ["crates"], "runners": ["cargo"]}},
            }
        ),
    )
    base = commit(repo)

    fake = _write_multi_manifest_fake_cargo_selective(tmp_path, repo, ["Cargo.toml"])
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")

    for path, content in (("README.md", "# Updated\n"), ("src/app.py", "X = 2\n")):
        write(repo, path, content)
        head = commit(repo)
        assert (
            work_plan_main(["--repo", str(repo), "--config", str(repo / ".github/ci-lanes.json"), "--base", base, "--head", head])
            == 0
        )
        payload = json.loads(capsys.readouterr().out)
        assert payload["lanes"] == {"rust": False}, payload["lane_reasons"]
        base = head


@requires_cargo
def test_r2_root_crate_with_python_lane_and_fixture_cargo_toml_skips_readme_and_keeps_py_clean(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Architect R2 #2 row 3: root crate + `pytest tests` + `tests/fixtures/x/Cargo.toml` skips README and keeps `py` clean."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        ".github/workflows/ci.yml",
        """\
on: [pull_request]
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{ steps.plan.outputs.lanes }}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
  py:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).py }}
    runs-on: ubuntu-latest
    steps:
      - run: pytest tests
  rust:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).rust }}
    runs-on: ubuntu-latest
    steps:
      - run: cargo test
""",
    )
    write(repo, "Cargo.toml", '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "src/lib.rs", "mod m;\n#[test] fn ok() { assert_eq!(m::v(), 1); }\n")
    write(repo, "src/m.rs", "pub fn v() -> i32 { 1 }\n")
    write(repo, "tests/test_py.py", "def test_py(): assert True\n")
    write(repo, "tests/fixtures/x/Cargo.toml", '[package]\nname = "fx"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "tests/fixtures/x/src/lib.rs", "#[test] fn fx_ok() {}\n")
    write(repo, "README.md", "# Docs\n")
    write(repo, ".gitignore", ".test-impact/\ntarget/\n")
    base = commit(repo)

    fake = _write_multi_manifest_fake_cargo_selective(tmp_path, repo, ["Cargo.toml"])
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")

    write(repo, "README.md", "# Updated\n")
    head_readme = commit(repo)
    assert work_plan_main(["--repo", str(repo), "--base", base, "--head", head_readme]) == 0
    payload_readme = json.loads(capsys.readouterr().out)
    assert payload_readme["lanes"] == {"py": False, "rust": False}, payload_readme["lane_reasons"]

    write(repo, "src/m.rs", "pub fn v() -> i32 { 2 }\n")
    head_rs = commit(repo)
    assert work_plan_main(["--repo", str(repo), "--base", head_readme, "--head", head_rs]) == 0
    payload_rs = json.loads(capsys.readouterr().out)
    assert payload_rs["lanes"] == {"py": False, "rust": True}, payload_rs["lane_reasons"]


def test_r2_python_only_repo_with_two_fixture_cargo_crates_does_not_trigger_cargo(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    """Architect R2 #2 row 4: Python-only repo with two fixture crates under `tests/fixtures/rust/` must not run `py`."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        ".github/workflows/ci.yml",
        """\
on: [pull_request]
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{ steps.plan.outputs.lanes }}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
  py:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).py }}
    runs-on: ubuntu-latest
    steps:
      - run: pytest tests
""",
    )
    write(repo, "src/app.py", "VAL = 1\n")
    write(repo, "tests/test_py.py", "def test_py(): assert True\n")
    for name in ("a", "b"):
        write(repo, f"tests/fixtures/rust/{name}/Cargo.toml", f'[package]\nname = "{name}"\nversion = "0.1.0"\n')
        write(repo, f"tests/fixtures/rust/{name}/src/lib.rs", "#[test] fn ok() {}\n")
    write(repo, "README.md", "# Docs\n")
    write(repo, ".gitignore", ".test-impact/\n")
    base = commit(repo)

    real_run = subprocess.run

    def guard_no_cargo(cmd, *args, **kwargs):
        if isinstance(cmd, (list, tuple)) and cmd and Path(str(cmd[0])).name == "cargo":
            raise AssertionError(f"Unexpected cargo invocation in Python-only repo: {cmd}")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", guard_no_cargo)

    for path, content in (("README.md", "# Updated\n"), ("src/app.py", "VAL = 2\n")):
        write(repo, path, content)
        head = commit(repo)
        assert work_plan_main(["--repo", str(repo), "--base", base, "--head", head]) == 0
        payload = json.loads(capsys.readouterr().out)
        assert payload["lanes"] == {"py": False}, payload["lane_reasons"]
        base = head


@requires_cargo
def test_r2_shell_comment_ending_in_backslash_does_not_hide_cargo_test(tmp_path: Path, capsys) -> None:
    """Architect R2 #3: `# comment \\` before `cargo test` must not comment out the following command."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        ".github/workflows/ci.yml",
        """\
on: [pull_request]
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{ steps.plan.outputs.lanes }}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
  rust:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).rust }}
    runs-on: ubuntu-latest
    steps:
      - run: |
          # run everything \\
          cargo test
""",
    )
    write(repo, "Cargo.toml", '[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "src/lib.rs", "#[test] fn ok() { assert_eq!(1, 1); }\n")
    write(repo, ".gitignore", ".test-impact/\ntarget/\n")
    base = commit(repo)

    assert cargo_command_lanes(WorkflowGraph(repo, base)) == {"rust"}

    write(repo, "src/lib.rs", "#[test] fn ok() { assert_eq!(1, 2); }\n")
    head = commit(repo)
    assert work_plan_main(["--repo", str(repo), "--base", base, "--head", head]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["lanes"] == {"rust": True}, payload["lane_reasons"]


# ---------------------------------------------------------------------------
# Round 3 review regressions
# ---------------------------------------------------------------------------


@requires_cargo
@pytest.mark.parametrize(
    ("tools_run", "tools_lane_doc"),
    [
        ("cargo test --manifest-path ${{ matrix.dir }}/Cargo.toml", {"roots": ["tools"]}),
        ("just test-tools", {"roots": ["tools"], "runners": ["cargo"]}),
    ],
)
def test_r3_parent_lane_root_over_excluded_workspace_catches_upstream_path_dep_and_skips_readme(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, tools_run: str, tools_lane_doc: dict
) -> None:
    """Architect R3 #1: parent lane root `tools` over excluded `tools/fuzz` catches upstream `crates/core` edit, skips README."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        ".github/workflows/ci.yml",
        f"""\
on: [pull_request]
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{{{ steps.plan.outputs.lanes }}}}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
        with:
          config: .github/ci-lanes.json
  rust:
    needs: plan
    if: ${{{{ fromJSON(needs.plan.outputs.lanes).rust }}}}
    runs-on: ubuntu-latest
    steps:
      - run: cargo test --workspace
  tools:
    needs: plan
    if: ${{{{ fromJSON(needs.plan.outputs.lanes).tools }}}}
    runs-on: ubuntu-latest
    steps:
      - run: {tools_run}
""",
    )
    write(repo, "Cargo.toml", '[workspace]\nmembers = ["crates/core"]\nexclude = ["tools"]\nresolver = "2"\n')
    write(repo, "crates/core/Cargo.toml", '[package]\nname = "core"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "crates/core/src/lib.rs", "pub fn val() -> i32 { 1 }\n#[test] fn core_ok() { assert_eq!(val(), 1); }\n")
    write(
        repo,
        "tools/fuzz/Cargo.toml",
        '[package]\nname = "fuzz"\nversion = "0.1.0"\nedition = "2021"\n'
        '[dependencies]\ncore = { path = "../../crates/core" }\n',
    )
    write(repo, "tools/fuzz/src/lib.rs", "#[test] fn fuzz_ok() { assert_eq!(core::val(), 1); }\n")
    write(repo, "README.md", "# Docs\n")
    write(repo, ".gitignore", ".test-impact/\ntarget/\n")
    write(
        repo,
        ".github/ci-lanes.json",
        json.dumps(
            {
                "extends": "workflow",
                "lanes": {
                    "rust": {"roots": ["crates"], "runners": ["cargo"]},
                    "tools": tools_lane_doc,
                },
            }
        ),
    )
    base = commit(repo)

    fake = _write_multi_manifest_fake_cargo_selective(tmp_path, repo, ["Cargo.toml", "tools/fuzz/Cargo.toml"])
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")

    # 1. Upstream path dependency edit (`crates/core/src/lib.rs`) must select BOTH `rust` and `tools`.
    write(repo, "crates/core/src/lib.rs", "pub fn val() -> i32 { 2 }\n#[test] fn core_ok() { assert_eq!(val(), 2); }\n")
    head_core = commit(repo)
    assert (
        work_plan_main(["--repo", str(repo), "--config", str(repo / ".github/ci-lanes.json"), "--base", base, "--head", head_core])
        == 0
    )
    payload_core = json.loads(capsys.readouterr().out)
    assert payload_core["lanes"] == {"rust": True, "tools": True}, payload_core["lane_reasons"]
    assert any(
        "crates/core/src/lib.rs" in r and "tools/fuzz" in r
        for r in payload_core["lane_reasons"]["tools"]
    ), payload_core["lane_reasons"]

    # 2. README.md edit must still select neither lane.
    write(repo, "README.md", "# Updated\n")
    head_readme = commit(repo)
    assert (
        work_plan_main(
            ["--repo", str(repo), "--config", str(repo / ".github/ci-lanes.json"), "--base", head_core, "--head", head_readme]
        )
        == 0
    )
    payload_readme = json.loads(capsys.readouterr().out)
    assert payload_readme["lanes"] == {"rust": False, "tools": False}, payload_readme["lane_reasons"]


@requires_cargo
@pytest.mark.parametrize("form", ["script", "and-chain"])
def test_r3_second_cargo_command_in_script_or_and_chain_catches_upstream_edit_and_skips_readme(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, form: str
) -> None:
    """GV R3 & Architect R3 #2: second Cargo command in `bash ci.sh` or `&&` chain records its manifest and catches upstream edits."""
    repo = tmp_path / "repo"
    _init_git(repo)
    other_run = (
        "bash ci.sh"
        if form == "script"
        else "cargo test --manifest-path other/Cargo.toml && cargo test --manifest-path fuzz/Cargo.toml"
    )
    write(
        repo,
        ".github/workflows/ci.yml",
        f"""\
on: [pull_request]
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{{{ steps.plan.outputs.lanes }}}}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
        with:
          config: .github/ci-lanes.json
  core:
    needs: plan
    if: ${{{{ fromJSON(needs.plan.outputs.lanes).core }}}}
    runs-on: ubuntu-latest
    steps:
      - run: cargo test -p core
  other:
    needs: plan
    if: ${{{{ fromJSON(needs.plan.outputs.lanes).other }}}}
    runs-on: ubuntu-latest
    steps:
      - run: {other_run}
""",
    )
    if form == "script":
        write(
            repo,
            "ci.sh",
            "set -e\ncargo test -p other\ncargo test --manifest-path fuzz/Cargo.toml\n",
        )
    write(repo, "Cargo.toml", '[workspace]\nmembers = ["core", "other"]\nexclude = ["fuzz"]\nresolver = "2"\n')
    write(repo, "core/Cargo.toml", '[package]\nname = "core"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "core/src/lib.rs", "pub fn val() -> i32 { 1 }\n#[test] fn core_ok() { assert_eq!(val(), 1); }\n")
    write(repo, "other/Cargo.toml", '[package]\nname = "other"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "other/src/lib.rs", "#[test] fn other_ok() {}\n")
    write(
        repo,
        "fuzz/Cargo.toml",
        '[package]\nname = "fuzz"\nversion = "0.1.0"\nedition = "2021"\n[dependencies]\ncore = { path = "../core" }\n',
    )
    write(repo, "fuzz/src/lib.rs", "#[test] fn fuzz_ok() { assert_eq!(core::val(), 1); }\n")
    write(repo, "README.md", "# Docs\n")
    write(repo, ".gitignore", ".test-impact/\ntarget/\n")
    write(
        repo,
        ".github/ci-lanes.json",
        json.dumps(
            {
                "extends": "workflow",
                "lanes": {
                    "core": {"roots": ["core"], "runners": ["cargo"]},
                    "other": {"roots": ["other"], "runners": ["cargo"]},
                },
            }
        ),
    )
    base = commit(repo)

    fake = _write_multi_manifest_fake_cargo_selective(tmp_path, repo, ["Cargo.toml", "fuzz/Cargo.toml"])
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")

    # 1. Upstream `core/src/lib.rs` edit must select BOTH `core` and `other` (via `fuzz`'s path dep on `core`).
    write(repo, "core/src/lib.rs", "pub fn val() -> i32 { 2 }\n#[test] fn core_ok() { assert_eq!(val(), 2); }\n")
    head_core = commit(repo)
    assert (
        work_plan_main(["--repo", str(repo), "--config", str(repo / ".github/ci-lanes.json"), "--base", base, "--head", head_core])
        == 0
    )
    payload_core = json.loads(capsys.readouterr().out)
    assert payload_core["lanes"] == {"core": True, "other": True}, payload_core["lane_reasons"]
    assert any(
        "unmapped affected Cargo test: fuzz/src/lib.rs; add its root to a lane" in r
        for r in payload_core["lane_reasons"]["other"]
    )

    # 2. README.md edit must select neither lane.
    write(repo, "README.md", "# Updated\n")
    head_readme = commit(repo)
    assert (
        work_plan_main(
            ["--repo", str(repo), "--config", str(repo / ".github/ci-lanes.json"), "--base", head_core, "--head", head_readme]
        )
        == 0
    )
    payload_readme = json.loads(capsys.readouterr().out)
    assert payload_readme["lanes"] == {"core": False, "other": False}, payload_readme["lane_reasons"]


# ---------------------------------------------------------------------------
# Round 4 review regressions
# ---------------------------------------------------------------------------


@requires_cargo
@pytest.mark.parametrize("with_runners", [False, True])
@pytest.mark.parametrize("excluded_fixture", [False, True])
def test_r4_roots_inside_crate_with_fixture_cargo_toml_skips_readme(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, with_runners: bool, excluded_fixture: bool
) -> None:
    """Architect R4 #1: single root crate with `roots: ["src", "tests"]` + fixture `tests/fixtures/x/Cargo.toml` skips README."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        ".github/workflows/ci.yml",
        """\
on: [pull_request]
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{ steps.plan.outputs.lanes }}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
        with:
          config: .github/ci-lanes.json
  rust:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).rust }}
    runs-on: ubuntu-latest
    steps:
      - run: cargo test
""",
    )
    exclude_block = '\n[workspace]\nexclude = ["tests/fixtures/x"]\n' if excluded_fixture else ""
    write(repo, "Cargo.toml", f'[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n{exclude_block}')
    write(repo, "src/lib.rs", "#[test] fn ok() {}\n")
    write(repo, "tests/integ.rs", "#[test] fn integ_ok() {}\n")
    write(repo, "tests/fixtures/x/Cargo.toml", '[package]\nname = "fx"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "tests/fixtures/x/src/lib.rs", "#[test] fn fx_ok() {}\n")
    write(repo, "src/app.py", "X = 1\n")
    write(repo, "README.md", "# Docs\n")
    write(repo, ".gitignore", ".test-impact/\ntarget/\n")
    lane_doc: dict[str, object] = {"roots": ["src", "tests"]}
    if with_runners:
        lane_doc["runners"] = ["cargo"]
    write(repo, ".github/ci-lanes.json", json.dumps({"extends": "workflow", "lanes": {"rust": lane_doc}}))
    base = commit(repo)

    fake = _write_multi_manifest_fake_cargo_selective(tmp_path, repo, ["Cargo.toml"])
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")

    for path, content in (("README.md", "# Updated\n"), ("src/app.py", "X = 2\n")):
        write(repo, path, content)
        head = commit(repo)
        assert (
            work_plan_main(["--repo", str(repo), "--config", str(repo / ".github/ci-lanes.json"), "--base", base, "--head", head])
            == 0
        )
        payload = json.loads(capsys.readouterr().out)
        assert payload["lanes"] == {"rust": False}, payload["lane_reasons"]
        base = head


@requires_cargo
@pytest.mark.parametrize("with_tools_member", [False, True])
def test_r4_two_lanes_over_same_excluded_workspace_and_member_sibling_both_catch_upstream_dep(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, with_tools_member: bool
) -> None:
    """Architect R4 #2: `fuzz` naming `tools/fuzz` + `tools` with parent root `["tools"]` BOTH catch upstream `crates/core`."""
    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        ".github/workflows/ci.yml",
        """\
on: [pull_request]
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{ steps.plan.outputs.lanes }}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
        with:
          config: .github/ci-lanes.json
  rust:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).rust }}
    runs-on: ubuntu-latest
    steps:
      - run: cargo test --workspace
  fuzz:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).fuzz }}
    runs-on: ubuntu-latest
    steps:
      - run: cargo test --manifest-path tools/fuzz/Cargo.toml --test smoke
  tools:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).tools }}
    runs-on: ubuntu-latest
    steps:
      - run: just test-tools
""",
    )
    members = '["crates/core", "tools/cli"]' if with_tools_member else '["crates/core"]'
    exclude = '["tools/fuzz"]' if with_tools_member else '["tools"]'
    write(repo, "Cargo.toml", f'[workspace]\nmembers = {members}\nexclude = {exclude}\nresolver = "2"\n')
    write(repo, "crates/core/Cargo.toml", '[package]\nname = "core"\nversion = "0.1.0"\nedition = "2021"\n')
    write(repo, "crates/core/src/lib.rs", "pub fn val() -> i32 { 1 }\n#[test] fn core_ok() { assert_eq!(val(), 1); }\n")
    if with_tools_member:
        write(repo, "tools/cli/Cargo.toml", '[package]\nname = "cli"\nversion = "0.1.0"\nedition = "2021"\n')
        write(repo, "tools/cli/src/lib.rs", "#[test] fn cli_ok() {}\n")
    # Also exercise `[target.'cfg(unix)'.dependencies]` path dependency resolution from TOML!
    write(
        repo,
        "tools/fuzz/Cargo.toml",
        '[package]\nname = "fuzz"\nversion = "0.1.0"\nedition = "2021"\n'
        '[target.\'cfg(unix)\'.dependencies]\ncore = { path = "../../crates/core" }\n',
    )
    write(repo, "tools/fuzz/src/lib.rs", "#[test] fn fuzz_ok() { assert_eq!(core::val(), 1); }\n")
    write(repo, "README.md", "# Docs\n")
    write(repo, ".gitignore", ".test-impact/\ntarget/\n")
    write(
        repo,
        ".github/ci-lanes.json",
        json.dumps(
            {
                "extends": "workflow",
                "lanes": {
                    "rust": {"roots": ["crates"], "runners": ["cargo"]},
                    "tools": {"roots": ["tools"], "runners": ["cargo"]},
                },
            }
        ),
    )
    base = commit(repo)

    fake = _write_multi_manifest_fake_cargo_selective(tmp_path, repo, ["Cargo.toml", "tools/fuzz/Cargo.toml"])
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")

    # 1. Upstream `crates/core/src/lib.rs` edit selects `rust`, `fuzz`, AND `tools`.
    write(repo, "crates/core/src/lib.rs", "pub fn val() -> i32 { 2 }\n#[test] fn core_ok() { assert_eq!(val(), 2); }\n")
    head_core = commit(repo)
    assert (
        work_plan_main(["--repo", str(repo), "--config", str(repo / ".github/ci-lanes.json"), "--base", base, "--head", head_core])
        == 0
    )
    payload_core = json.loads(capsys.readouterr().out)
    assert payload_core["lanes"] == {"fuzz": True, "rust": True, "tools": True}, payload_core["lane_reasons"]

    # 2. README.md edit selects none of the three lanes.
    write(repo, "README.md", "# Updated\n")
    head_readme = commit(repo)
    assert (
        work_plan_main(
            ["--repo", str(repo), "--config", str(repo / ".github/ci-lanes.json"), "--base", head_core, "--head", head_readme]
        )
        == 0
    )
    payload_readme = json.loads(capsys.readouterr().out)
    assert payload_readme["lanes"] == {"fuzz": False, "rust": False, "tools": False}, payload_readme["lane_reasons"]


@pytest.mark.parametrize(
    "command",
    [
        "cargo test -p other && (cd fuzz && cargo test)",
        "cargo test -p other && { cd fuzz; cargo test; }",
        "pushd fuzz && cargo test && popd && cargo test -p other",
    ],
)
def test_r4_subshell_brace_and_pushd_cd_capture_second_cargo_manifest(tmp_path: Path, command: str) -> None:
    """Architect R4 #3: `(cd fuzz && cargo test)`, `{ cd fuzz; cargo test; }`, and `pushd` capture both manifests."""
    from ci_esta.testing.lane_inference import cargo_command_manifests

    repo = tmp_path / "repo"
    _init_git(repo)
    write(
        repo,
        ".github/workflows/ci.yml",
        f"""\
on: [pull_request]
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{{{ steps.plan.outputs.lanes }}}}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
  other:
    needs: plan
    if: ${{{{ fromJSON(needs.plan.outputs.lanes).other }}}}
    runs-on: ubuntu-latest
    steps:
      - run: {command}
""",
    )
    write(repo, "Cargo.toml", '[workspace]\nmembers = ["other"]\nexclude = ["fuzz"]\n')
    write(repo, "other/Cargo.toml", '[package]\nname = "other"\nversion = "0.1.0"\n')
    write(repo, "other/src/lib.rs", "#[test] fn other_ok() {}\n")
    write(repo, "fuzz/Cargo.toml", '[package]\nname = "fuzz"\nversion = "0.1.0"\n')
    write(repo, "fuzz/src/lib.rs", "#[test] fn fuzz_ok() {}\n")
    base = commit(repo)

    assert cargo_command_manifests(WorkflowGraph(repo, base)) == {"other": {"Cargo.toml", "fuzz/Cargo.toml"}}
