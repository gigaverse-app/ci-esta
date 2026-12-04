"""plan-work installs Bun for repositories with Bun tests, so their lanes are planned rather than all run."""

import subprocess
from pathlib import Path

import pytest
import yaml

from ci_esta.testing.bun import runtime
from tests.testing.git_repo import commit, write

ROOT = Path(__file__).resolve().parents[2]


def decide(repo: Path, files: dict[str, str], monkeypatch: pytest.MonkeyPatch, bun: str | None) -> dict[str, str]:
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for name, content in files.items():
        write(repo, name, content)
    commit(repo)
    monkeypatch.setattr(runtime.shutil, "which", lambda name: bun if name == "bun" else None)
    output = repo.parent / f"{repo.name}-output"
    assert runtime.main(["--repo", str(repo), "--github-output", str(output)]) == 0
    return dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())


@pytest.mark.parametrize(
    ("files", "expected"),
    [
        # No tests the Bun graph plans: nothing to install.
        ({"README.md": "# docs\n", "tests/test_app.py": "def test_app(): pass\n"}, {"install": "false"}),
        # Bun tests, pinned by each version file oven-sh/setup-bun reads.
        (
            {"web/app.test.ts": "// test\n", ".bun-version": "1.3.14\n"},
            {"install": "true", "version-file": ".bun-version"},
        ),
        (
            {"web/app_spec.mjs": "// test\n", ".tool-versions": "nodejs 24.0.0\nbun 1.3.14\n"},
            {"install": "true", "version-file": ".tool-versions"},
        ),
        (
            {"web/app.test.tsx": "// test\n", "package.json": '{"packageManager": "bun@1.3.14"}\n'},
            {"install": "true", "version-file": "package.json"},
        ),
        # A version file that pins something else is not Bun's: the latest Bun.
        (
            {"web/app.test.js": "// test\n", ".tool-versions": "nodejs 24.0.0\n", "package.json": '{"name": "web"}\n'},
            {"install": "true", "version-file": ""},
        ),
    ],
)
def test_bun_is_installed_only_for_repositories_with_bun_tests(tmp_path, monkeypatch, files, expected):
    assert decide(tmp_path / "repo", files, monkeypatch, bun=None) == expected


def test_a_bun_the_caller_installed_is_kept(tmp_path, monkeypatch):
    assert decide(tmp_path / "repo", {"web/app.test.ts": "// test\n"}, monkeypatch, bun="/usr/bin/bun") == {
        "install": "false"
    }


def test_the_action_installs_bun_only_when_needed_and_never_fails_planning_on_it():
    steps = yaml.safe_load((ROOT / "actions/plan-work/action.yml").read_text(encoding="utf-8"))["runs"]["steps"]
    names = [step.get("id") or step.get("uses") for step in steps]
    setup = next(step for step in steps if str(step.get("uses", "")).startswith("oven-sh/setup-bun@"))
    assert names.index("bun") < names.index(setup["uses"]) < names.index("plan")
    assert setup["if"] == "${{ steps.bun.outputs.install == 'true' }}"
    assert setup["continue-on-error"] is True
    # Both steps share the locked tool-runtime helper, so the decision adds no second sync or build.
    decide_step, plan_step = (next(step for step in steps if step.get("id") == name) for name in ("bun", "plan"))
    assert 'scripts/ci/tool-runtime.sh' in decide_step["run"]
    assert 'scripts/ci/tool-runtime.sh' in plan_step["run"]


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
    monkeypatch.setattr(runtime.shutil, "which", lambda name: None)
    output = tmp_path / "out-skip"
    assert (
        runtime.main(["--repo", str(repo), "--config", ".github/test-lanes.json", "--github-output", str(output)])
        == 0
    )
    assert dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines()) == {"install": "false"}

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
        runtime.main(
            ["--repo", str(repo), "--config", ".github/test-lanes.json", "--github-output", str(output_install)]
        )
        == 0
    )
    assert dict(line.split("=", 1) for line in output_install.read_text(encoding="utf-8").splitlines()) == {
        "install": "true",
        "version-file": "",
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
    monkeypatch.setattr(runtime.shutil, "which", lambda name: None)
    output = tmp_path / "out-inferred"
    assert runtime.main(["--repo", str(repo), "--github-output", str(output)]) == 0
    assert dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines()) == {"install": "false"}
