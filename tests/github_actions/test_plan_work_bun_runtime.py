"""plan-work probes Bun and cargo-selective needs once, skipping both on full checkpoints."""

import subprocess
from pathlib import Path

import pytest
import yaml

from ci_esta.testing import planner_tools
from tests.testing.git_repo import commit, write

ROOT = Path(__file__).resolve().parents[2]


def decide(
    repo: Path,
    files: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    bun: str | None,
    *,
    cargo_selective: str | None = None,
    install_cargo_selective: str = "false",
    full: str = "false",
) -> dict[str, str]:
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for name, content in files.items():
        write(repo, name, content)
    commit(repo)

    def _which(name: str) -> str | None:
        if name == "bun":
            return bun
        if name == "cargo-selective":
            return cargo_selective
        return None

    monkeypatch.setattr(planner_tools.shutil, "which", _which)
    output = repo.parent / f"{repo.name}-output"
    assert (
        planner_tools.main(
            [
                "--repo",
                str(repo),
                "--full",
                full,
                "--install-cargo-selective",
                install_cargo_selective,
                "--github-output",
                str(output),
            ]
        )
        == 0
    )
    return dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        # No tests the Bun graph plans: nothing to install.
        (
            {"README.md": "# docs\n", "tests/test_app.py": "def test_app(): pass\n"},
            {"install-bun": "false", "install-cargo-selective": "false"},
        ),
        # Bun tests, pinned by each version file oven-sh/setup-bun reads.
        (
            {"web/app.test.ts": "// test\n", ".bun-version": "1.3.14\n"},
            {"install-bun": "true", "bun-version-file": ".bun-version", "install-cargo-selective": "false"},
        ),
        (
            {"web/app_spec.mjs": "// test\n", ".tool-versions": "nodejs 24.0.0\nbun 1.3.14\n"},
            {"install-bun": "true", "bun-version-file": ".tool-versions", "install-cargo-selective": "false"},
        ),
        (
            {"web/app.test.tsx": "// test\n", "package.json": '{"packageManager": "bun@1.3.14"}\n'},
            {"install-bun": "true", "bun-version-file": "package.json", "install-cargo-selective": "false"},
        ),
        # A version file that pins something else is not Bun's: the latest Bun.
        (
            {"web/app.test.js": "// test\n", ".tool-versions": "nodejs 24.0.0\n", "package.json": '{"name": "web"}\n'},
            {"install-bun": "true", "bun-version-file": "", "install-cargo-selective": "false"},
        ),
    ],
)
def test_bun_is_installed_only_for_repositories_with_bun_tests(tmp_path, monkeypatch, files, expected):
    assert decide(tmp_path / "repo", files, monkeypatch, bun=None) == expected


def test_a_bun_the_caller_installed_is_kept(tmp_path, monkeypatch):
    assert decide(tmp_path / "repo", {"web/app.test.ts": "// test\n"}, monkeypatch, bun="/usr/bin/bun") == {
        "install-bun": "false",
        "install-cargo-selective": "false",
    }


def test_full_checkpoint_skips_both_bun_and_cargo_selective_installs(tmp_path, monkeypatch):
    files = {
        "web/app.test.ts": "// test\n",
        "Cargo.toml": '[package]\nname = "demo"\nversion = "0.1.0"\n',
        "src/lib.rs": "#[test] fn ok() {}\n",
    }
    assert decide(
        tmp_path / "repo-selective",
        files,
        monkeypatch,
        bun=None,
        install_cargo_selective="true",
        full="false",
    ) == {"install-bun": "true", "bun-version-file": "", "install-cargo-selective": "true"}

    assert decide(
        tmp_path / "repo-full",
        files,
        monkeypatch,
        bun=None,
        install_cargo_selective="true",
        full="true",
    ) == {"install-bun": "false", "install-cargo-selective": "false"}


def test_the_action_installs_bun_only_when_needed_and_never_fails_planning_on_it():
    steps = yaml.safe_load((ROOT / "actions/plan-work/action.yml").read_text(encoding="utf-8"))["runs"]["steps"]
    names = [step.get("id") or step.get("uses") for step in steps]
    setup = next(step for step in steps if str(step.get("uses", "")).startswith("oven-sh/setup-bun@"))
    assert names.index("tools") < names.index(setup["uses"]) < names.index("cargo-selective") < names.index("plan")
    assert setup["if"] == "${{ steps.tools.outputs.install-bun == 'true' }}"
    assert setup["continue-on-error"] is True
    # Both steps share the locked tool-runtime helper, so the decision adds no second sync or build.
    decide_step, plan_step = (next(step for step in steps if step.get("id") == name) for name in ("tools", "plan"))
    assert "scripts/ci/tool-runtime.sh" in decide_step["run"]
    assert "scripts/ci/tool-runtime.sh" in plan_step["run"]


def test_bun_is_skipped_when_no_configured_or_inferred_lane_owns_js_tests(tmp_path, monkeypatch):
    # A Python repository with helper Node tests outside its configured lane roots does not need Bun.
    repo = tmp_path / "repo"
    files = {
        "tests/test_app.py": "def test_app(): pass\n",
        "counter/test/tally.test.js": "// node --test helper\n",
        ".github/test-lanes.json": (
            '{"graph": {"module_roots": ["src"], "test_roots": ["tests"]},'
            ' "lanes": {"tests": {"roots": ["tests"]}}}\n'
        ),
    }
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for name, content in files.items():
        write(repo, name, content)
    commit(repo)
    monkeypatch.setattr(planner_tools.shutil, "which", lambda name: None)
    output = tmp_path / "out-skip"
    assert (
        planner_tools.main(
            ["--repo", str(repo), "--config", ".github/test-lanes.json", "--full", "false", "--github-output", str(output)]
        )
        == 0
    )
    assert dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines()) == {
        "install-bun": "false",
        "install-cargo-selective": "false",
    }

    # Once a lane root covers the JS/TS test file, Bun is installed.
    write(
        repo,
        ".github/test-lanes.json",
        '{"graph": {"module_roots": ["src"], "test_roots": ["tests", "counter"]},'
        ' "lanes": {"tests": {"roots": ["tests", "counter"]}}}\n',
    )
    commit(repo)
    output_install = tmp_path / "out-install"
    assert (
        planner_tools.main(
            [
                "--repo",
                str(repo),
                "--config",
                ".github/test-lanes.json",
                "--full",
                "false",
                "--github-output",
                str(output_install),
            ]
        )
        == 0
    )
    assert dict(line.split("=", 1) for line in output_install.read_text(encoding="utf-8").splitlines()) == {
        "install-bun": "true",
        "bun-version-file": "",
        "install-cargo-selective": "false",
    }


def test_bun_is_skipped_when_inferred_workflow_lanes_do_not_cover_js_tests(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    workflow = """on: pull_request
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{ steps.plan.outputs.lanes }}
    steps:
      - uses: actions/checkout@v7
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
  tests:
    needs: plan
    if: ${{ fromJSON(needs.plan.outputs.lanes).tests }}
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest tests
"""
    files = {
        "tests/test_app.py": "def test_app(): pass\n",
        "report/publish.test.cjs": "// node --test helper\n",
        ".github/workflows/ci.yml": workflow,
    }
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for name, content in files.items():
        write(repo, name, content)
    commit(repo)
    monkeypatch.setattr(planner_tools.shutil, "which", lambda name: None)
    output = tmp_path / "out-inferred"
    assert planner_tools.main(["--repo", str(repo), "--full", "false", "--github-output", str(output)]) == 0
    assert dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines()) == {
        "install-bun": "false",
        "install-cargo-selective": "false",
    }
