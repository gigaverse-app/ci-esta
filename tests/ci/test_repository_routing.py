"""Exercise the shipped lane config on committed real Git changes."""
# gv:test-dependency: tests/github_actions/.gv-dependencies.yaml
# gv:test-dependency: .github/test-lanes.json
# gv:test-dependency: .github/workflows/ci.yml
# gv:test-dependency: .github/workflows/public-actions.yml
# gv:test-dependency: contracts/**/*.py
# gv:test-dependency: tests/testing/merged_pr_server.py
# gv:test-dependency: .github/validation-inputs.json
# gv:test-dependency: tests/test_skills.py
import json
import shutil
import subprocess
from contextlib import closing
from pathlib import Path

import pytest
from pytest_selective.ci import LaneConfig
from pytest_selective.impact_graph import GraphCache, matches, reachable
from pytest_selective.impact_models import ImpactConfig, Snapshot
from pytest_selective.impact_selection import affected

from ci_esta.git import tracked_files
from ci_esta.testing.bun.graph import test_inputs as build_test_inputs
from ci_esta.testing.work_plan import plan_work as plan
from tests.testing.git_repo import commit, write

ROOT = Path(__file__).resolve().parents[2]


DOCS_ONLY = ["README.md", "docs/critical-path.md", "documentation/requirements.txt", "documentation/requirements.in",
             "examples/pytest-shards/README.md", "actions/service-container/README.md", "mkdocs.yml",
             ".readthedocs.yaml", "CHANGELOG.md", ".github/pull_request_template.md"]


def committed_changes(tmp_path: Path, *paths: str) -> tuple[str, str]:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    write(tmp_path, "pyproject.toml", (ROOT / "pyproject.toml").read_text())
    write(tmp_path, "src/example.py", "VALUE = 1")
    write(tmp_path, "tests/test_example.py", "from example import VALUE\ndef test_value(): assert VALUE")
    # A second test keeps a one-test change from counting as "all graph test files affected".
    write(tmp_path, "tests/test_other.py", "def test_other(): pass")
    # The observer executes this local reusable workflow. Keep that invocation valid
    # even though this fixture contains only the workflows relevant to the change.
    if ".github/workflows/observe-ci.yml" in paths:
        write(tmp_path, ".github/workflows/report.yml", (ROOT / ".github/workflows/report.yml").read_text())
    for path in paths:
        if path.startswith(".github/workflows/"):
            write(tmp_path, path, (ROOT / path).read_text())
    base = commit(tmp_path)
    for path in paths:
        content = (ROOT / path).read_text() if path.startswith(".github/workflows/") else ""
        write(tmp_path, path, content + "\n# change\n")
    head = commit(tmp_path)
    return base, head


def lanes_for(tmp_path: Path, *paths: str) -> dict[str, bool]:
    base, head = committed_changes(tmp_path, *paths)
    config = LaneConfig.model_validate_json((ROOT / ".github/test-lanes.json").read_text())
    assert all(plan(tmp_path, config, "f" * 40, head).lanes.values())
    return plan(tmp_path, config, base, head).lanes


@pytest.mark.parametrize("path, tests, package", [
    ("action.yml", True, True),
    ("actions/setup-cached-uv/action.yml", True, True),
    ("actions/setup-cached-uv/helper.py", True, True),
    ("actions/new-action/index.ts", True, True),
    ("actions/new-action/extensionless", True, True),
    ("actions/new-action/nested/helper.py", True, True),
    ("examples/nested/project/bun.lock", True, True),
    ("examples/nested/project/README.md", False, False),
    ("actions/README.md", True, False),
    ("actions/service-container/README.md", False, False),
    ("examples/gigaverse-ci-drill.yaml", True, True),
    ("examples/bun-cache/.bun-version", True, True),
    ("examples/bun-cache/bun.lock", True, True),
    ("examples/pytest-shards/README.md", False, False),
    ("README.md", False, True), ("LICENSE", False, True), ("docs/critical-path.md", False, False),
    ("documentation/requirements.txt", False, False), ("documentation/requirements.in", False, False),
    ("mkdocs.yml", False, False), (".readthedocs.yaml", False, False),
    (".github/workflows/observe-ci.yml", False, False), (".github/pull_request_template.md", False, False),
    ("src/example.py", True, True), ("tests/test_example.py", True, False), ("scripts/ci/setup.py", True, True),
    ("uv.lock", True, True), ("importlinter.toml", True, True), (".github/workflows/ci.yml", True, True),
    ("src/ci_esta/testing/bun/selection.py", True, True),
    ("actions/resolve-lane-evidence/merged.cjs", True, True),
    ("src/helpers.ts", True, True),
    ("tests/github_actions/future.test.mjs", True, False),
    ("tests/github_actions/future.test.cjs", True, False),
    ("scripts/ci/helper.ts", True, True),
    (".github/workflows/public-actions.yml", True, True),
    (".github/validation-inputs.json", True, True),
])
def test_repository_lane_inputs(tmp_path, path, tests, package):
    lanes = lanes_for(tmp_path, path)
    assert lanes["tests"] == tests
    assert lanes["package"] == package


def test_documentation_only_commit_selects_no_tests(tmp_path):
    """README.md is the packaged long description, so only metadata checks may run."""
    # README's generated contract block is an explicit input to the contract reporter.
    assert lanes_for(tmp_path, *DOCS_ONLY) == {"tests": False, "package": True, "quint": True}
    assert lanes_for(tmp_path / "prose", *(path for path in DOCS_ONLY if path != "README.md")) == {
        "tests": False, "package": False, "quint": False}


@pytest.mark.parametrize("path", ["README.md", "contracts/merged_pr/merged_pr_evidence.qnt", "contracts/merged_pr/contract.qnt",
                                  "src/ci_esta/testing/merged_pr_timings.py", "tests/testing/merged_pr_server.py",
                                  # Reached only through ci_observability.models, which the contracts import.
                                  "src/ci_esta/measurements.py"])
def test_model_contract_tracks_implementation_and_remote_fixture(tmp_path, path):
    assert lanes_for(tmp_path, path)["quint"] is True


def head_graph(tmp_path: Path, graph: ImpactConfig) -> Snapshot:
    with closing(GraphCache(tmp_path / "cache.sqlite3")) as cache:
        return cache.snapshot(ROOT, "HEAD", graph)


def test_every_file_the_model_contract_imports_selects_its_lane(tmp_path):
    """The lane's inputs are written by hand, so compare them with the import graph on every change."""
    config = LaneConfig.model_validate_json((ROOT / ".github/test-lanes.json").read_text())
    # contracts/quint.ini puts these directories on the import path.
    graph = config.graph.model_copy(update={
        "test_roots": ["contracts"], "module_roots": ["src", ".", "contracts/merged_pr"]})
    snapshot = head_graph(tmp_path, graph)
    contract = "contracts/merged_pr/test_merged_pr_contract.py"
    imported = reachable(snapshot.edges, {contract}) & set(snapshot.files)
    assert {"src/ci_esta/measurements.py", "tests/testing/merged_pr_server.py"} <= imported
    missing = sorted(path for path in imported
                     if not matches(path, config.lanes["quint"].inputs) and not config.is_global_input(path))
    assert missing == [], "add these to the quint lane's inputs in .github/test-lanes.json"


def test_every_skill_file_selects_the_test_that_reads_the_skills(tmp_path):
    config = LaneConfig.model_validate_json((ROOT / ".github/test-lanes.json").read_text())
    snapshot = head_graph(tmp_path, config.graph)
    skills = {path for path in snapshot.files if path.startswith("skills/")}
    assert skills and skills <= reachable(snapshot.edges, {"tests/test_skills.py"})
    # Otherwise a changed skill keeps the identity of an earlier validation, and its proof is reused.
    assert "skills" in json.loads((ROOT / ".github/validation-inputs.json").read_text())


@pytest.mark.parametrize("path, expected", [
    ("docs/critical-path.md", []),
    ("src/example.py", ["tests/test_example.py"]),
    ("scripts/ci/setup.py", ["tests/test_example.py", "tests/test_other.py"]),
    (".github/workflows/ci.yml", ["tests/test_example.py", "tests/test_other.py"]),
])
def test_file_plan_narrows_source_and_preserves_execution_inputs(tmp_path, path, expected):
    base, head = committed_changes(tmp_path, path)
    config = LaneConfig.model_validate_json((ROOT / ".github/test-lanes.json").read_text()).file_config()
    with closing(GraphCache(tmp_path / "cache.sqlite3")) as cache:
        assert affected(tmp_path, base, head, config, cache).selected == expected


@pytest.mark.skipif(shutil.which("bun") is None, reason="Bun graph runs in Runtime contracts")
def test_repository_bun_readers_have_complete_dependency_graph():
    """The shipped graph skips prose and keeps both subprocess entry points reachable."""
    repo = ROOT
    readers = ["tests/github_actions/bun-selection.test.mjs", "tests/github_actions/deployment-observer.test.mjs"]
    graph = build_test_inputs(repo, readers, "bun", set(tracked_files(repo)))
    assert all("README.md" not in graph[reader] for reader in readers)
    assert "src/ci_esta/testing/bun/cli.py" in graph[readers[0]]
    assert {"actions/observe-deployment/run.mjs", "actions/observe-deployment/observe.mjs"} <= graph[readers[1]]
