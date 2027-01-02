"""Jobs that build the package run when the package's inputs change, on real Git commits and real builds."""

import shutil
import subprocess
from pathlib import Path

import pytest
from pytest_selective.ci import Lane, LaneConfig
from pytest_selective.impact_graph import policy_fingerprints
from pytest_selective.impact_models import GitTree, ImpactConfig

from ci_esta.package_inputs import PackageKind, package_inputs
from ci_esta.testing.work_plan import plan_work
from ci_esta.workflow_graph import WorkflowGraph
from tests.testing.git_repo import commit, write

CI = """\
name: CI
on: [pull_request]
jobs:
  select-tests:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{ steps.plan.outputs.lanes }}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
        with:
          config: .github/test-lanes.json
  unit:
    needs: select-tests
    if: ${{ fromJSON(needs.select-tests.outputs.lanes).unit }}
    runs-on: ubuntu-latest
    steps:
      - run: pytest tests
  build:
    needs: select-tests
    if: ${{ fromJSON(needs.select-tests.outputs.lanes).package }}
    runs-on: ubuntu-latest
    steps:
      - run: {build}
"""
PYPROJECT = """\
[build-system]
requires = ["hatchling"]
build-backend = "{backend}"

[project]
name = "sample"
version = "1.0.0"
readme = "README.md"
license-files = ["LICENSE"]

[tool.hatch.build.targets.wheel]
packages = ["src/sample"]
"""


def lanes() -> LaneConfig:
    return LaneConfig(
        graph=ImpactConfig(module_roots=["src", "."], test_roots=["tests"]),
        # A lane needs roots or inputs; the package lane's inputs come from the build itself.
        lanes={"unit": Lane(roots=["tests"]), "package": Lane(inputs=["pyproject.toml"])},
    )


def reviewed(repo: Path, config: LaneConfig) -> LaneConfig:
    """Record the fixture's reviewed pytest policy, as an adopter does with `pytest-selective fingerprints`."""
    listing = subprocess.run(
        ["git", "-C", str(repo), "ls-tree", "-r", "HEAD"], capture_output=True, text=True, check=True
    )
    files = {line.split("	", 1)[1]: line.split()[2] for line in listing.stdout.splitlines()}
    tree = GitTree(tree="HEAD", files=files, links=[])
    graph = config.graph.model_copy(update={"pytest_policy": policy_fingerprints(repo, tree)})
    return config.model_copy(update={"graph": graph})


def repository(tmp_path: Path, *, build: str) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    write(tmp_path, ".github/workflows/ci.yml", CI.replace("{build}", build))
    write(tmp_path, ".github/test-lanes.json", lanes().model_dump_json())


@pytest.fixture
def python_package(tmp_path: Path) -> tuple[Path, str]:
    repository(tmp_path, build="uv build && uvx twine check --strict dist/*")
    write(tmp_path, "pyproject.toml", PYPROJECT.format(backend="hatchling.build"))
    write(tmp_path, "src/sample/__init__.py", "from sample.value import VALUE\n")
    write(tmp_path, "src/sample/value.py", "VALUE = 1\n")
    write(tmp_path, "src/sample/extra.py", "EXTRA = 1\n")
    write(tmp_path, "tests/test_value.py", "from sample.value import VALUE\ndef test_value(): assert VALUE\n")
    write(tmp_path, "tests/test_other.py", "def test_other(): assert True\n")
    write(tmp_path, "README.md", "# Sample\n")
    write(tmp_path, "LICENSE", "Apache-2.0\n")
    write(tmp_path, "docs/guide.md", "# Guide\n")
    return tmp_path, commit(tmp_path)


uv = pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv to build the wheel")


@uv
@pytest.mark.parametrize(
    ("path", "content", "expected"),
    [
        # The wheel's metadata embeds the README and the license.
        ("README.md", "# Changed\n", {"unit": False, "package": True}),
        ("LICENSE", "MIT\n", {"unit": False, "package": True}),
        # Documentation the build does not include selects nothing.
        ("docs/guide.md", "# Changed\n", {"unit": False, "package": False}),
        # Package sources run the tests that import them and the build.
        ("src/sample/value.py", "VALUE = 2\n", {"unit": True, "package": True}),
        # Tests are not in the wheel.
        (
            "tests/test_value.py",
            "from sample.value import VALUE\ndef test_value(): assert VALUE == 1\n",
            {"unit": True, "package": False},
        ),
    ],
)
def test_a_changed_package_input_runs_the_build(python_package, path, content, expected):
    repo, base = python_package
    write(repo, path, content)
    result = plan_work(repo, reviewed(repo, lanes()), base, commit(repo))
    assert result.lanes == expected, result.lane_reasons


@uv
def test_a_file_the_wheel_ships_under_another_name_runs_the_build(python_package):
    """Hatch's `force-include` renames the file, so its installed path says nothing about its source."""
    repo, _ = python_package
    write(repo, "pyproject.toml", PYPROJECT.format(backend="hatchling.build")
          + '\n[tool.hatch.build.targets.wheel.force-include]\n"docs/schema.json" = "sample/_resources/contract.json"\n')
    write(repo, "docs/schema.json", '{"version": 1}\n')
    base = commit(repo)
    config = reviewed(repo, lanes())
    write(repo, "docs/schema.json", '{"version": 2}\n')
    result = plan_work(repo, config, base, commit(repo))
    assert result.lane_reasons["package"] == ["package input: docs/schema.json (pyproject.toml)"]
    # The control: a file beside it that the wheel does not ship still selects nothing.
    base = commit(repo)
    write(repo, "docs/guide.md", "# Changed\n")
    assert plan_work(repo, config, base, commit(repo)).lanes == {"unit": False, "package": False}


@uv
def test_a_deleted_package_file_runs_the_build(python_package):
    repo, base = python_package
    (repo / "src/sample/extra.py").unlink()
    result = plan_work(repo, reviewed(repo, lanes()), base, commit(repo))
    assert result.lanes["package"] is True
    assert "package input deleted: src/sample/extra.py (pyproject.toml)" in result.lane_reasons["package"]


@uv
def test_evidence_names_the_input_and_the_manifest(python_package):
    repo, base = python_package
    write(repo, "README.md", "# Changed\n")
    result = plan_work(repo, reviewed(repo, lanes()), base, commit(repo))
    assert result.lane_reasons["package"] == ["package input: README.md (pyproject.toml)"]


@uv
def test_a_package_that_cannot_be_built_runs_the_build(python_package):
    repo, _ = python_package
    write(repo, "pyproject.toml", PYPROJECT.format(backend="no_such_backend.build"))
    base = commit(repo)
    write(repo, "docs/guide.md", "# Changed\n")
    result = plan_work(repo, reviewed(repo, lanes()), base, commit(repo))
    assert result.lanes["package"] is True
    assert result.lane_reasons["package"][0].startswith("full-suite fallback: package inputs unavailable")


npm = pytest.mark.skipif(shutil.which("npm") is None, reason="needs npm to list the package")


def _write_python_project(repo: Path, *, backend: str = "hatchling.build") -> None:
    write(repo, "pyproject.toml", PYPROJECT.format(backend=backend))
    write(repo, "src/sample/__init__.py", "VALUE = 1\n")
    write(repo, "README.md", "# Sample\n")
    write(repo, "LICENSE", "Apache-2.0\n")


def _write_node_project(repo: Path, directory: str = "", *, private: bool = False) -> None:
    prefix = f"{directory}/" if directory else ""
    extra = ', "private": true' if private else ""
    write(repo, f"{prefix}package.json", f'{{"name": "pkg", "version": "1.0.0"{extra}, "files": ["lib"]}}\n')
    write(repo, f"{prefix}lib/index.js", "module.exports = 1;\n")


def _single_lane_config(repo: Path, lane: str = "package", *, inputs: list[str]) -> LaneConfig:
    return reviewed(
        repo,
        LaneConfig(
            graph=ImpactConfig(module_roots=["src", "."], test_roots=["."]),
            lanes={lane: Lane(inputs=inputs)},
        ),
    )


@npm
@pytest.mark.parametrize(
    ("path", "expected"),
    [("lib/index.js", True), ("README.md", True), ("docs/guide.md", False), ("scripts/release.js", False)],
)
def test_an_npm_package_is_listed_by_npm_pack(tmp_path, path, expected):
    repository(tmp_path, build="npm pack")
    _write_node_project(tmp_path)
    write(tmp_path, "README.md", "# Sample\n")
    write(tmp_path, "docs/guide.md", "# Guide\n")
    write(tmp_path, "scripts/release.js", "console.log('release');\n")
    base = commit(tmp_path)
    write(tmp_path, path, "// changed\n")
    result = plan_work(tmp_path, _single_lane_config(tmp_path, inputs=["pyproject.toml"]), base, commit(tmp_path))
    assert result.lanes == {"package": expected}, result.lane_reasons


@pytest.mark.parametrize(
    "command",
    [
        "uv build",
        "python -m build",
        "python3 -m build",
        "pip wheel .",
        "hatch build",
        "poetry build",
        "pdm build",
        "flit build",
        "twine check dist/*",
        "pip install .",
    ],
)
def test_python_packaging_commands_classify_as_python_package_lanes(tmp_path, command):
    repository(tmp_path, build=command)
    graph = WorkflowGraph(tmp_path, commit(tmp_path))
    assert graph.package_lanes(PackageKind.PYTHON) == {"package"}
    assert graph.package_lanes(PackageKind.NODE) == set()
    assert graph.package_lanes() == {"package"}


@pytest.mark.parametrize(
    ("command", "expected_node"),
    [
        ("cargo package --locked --no-verify", set()),
        ("tar -czf release.tar.gz dist/", set()),
        ("maturin build --release", set()),
        ("yarn pack --dry-run", {"package"}),
        ("npm pack", {"package"}),
        ("pnpm pack", {"package"}),
        ("bun pm pack", {"package"}),
    ],
)
def test_non_python_packaging_commands_classify_by_ecosystem(tmp_path, command, expected_node):
    repository(tmp_path, build=command)
    graph = WorkflowGraph(tmp_path, commit(tmp_path))
    assert graph.package_lanes(PackageKind.PYTHON) == set()
    assert graph.package_lanes(PackageKind.NODE) == expected_node


@pytest.mark.parametrize(
    "command",
    ["cargo package --locked --no-verify", "tar -czf release.tar.gz dist/", "maturin build --release"],
)
def test_unrecognized_packaging_commands_do_not_build_nested_pyproject(tmp_path, command):
    repository(tmp_path, build=command)
    write(tmp_path, "pypi/pyproject.toml", PYPROJECT.format(backend="no_such_backend.build"))
    write(tmp_path, "docs/guide.md", "# Guide\n")
    base = commit(tmp_path)
    write(tmp_path, "docs/guide.md", "# Changed\n")
    config = _single_lane_config(tmp_path, inputs=["Cargo.toml"])
    result = plan_work(tmp_path, config, base, commit(tmp_path))
    assert result.lanes == {"package": False}, result.lane_reasons


def test_unknown_package_kind_raises_value_error(tmp_path):
    repository(tmp_path, build="uv build")
    graph = WorkflowGraph(tmp_path, commit(tmp_path))
    with pytest.raises(ValueError, match="unknown package kind"):
        package_inputs(tmp_path, graph.files, kinds={"rust"})
    with pytest.raises(ValueError, match="rust"):
        graph.package_lanes("rust")


@npm
def test_yarn_tarball_job_does_not_build_nested_pyproject(tmp_path):
    """Reproduces git-cliff: a Yarn tarball job must not invoke `uv build --wheel` on `pypi/pyproject.toml`."""
    workflow = CI.replace("build:", "tarball:").replace(".package", ".tarball").replace(
        "      - run: {build}",
        "      - working-directory: npm/pkg\n        run: yarn pack --dry-run",
    )
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    write(tmp_path, ".github/workflows/ci.yml", workflow)
    write(tmp_path, "pypi/pyproject.toml", '[build-system]\nrequires = ["maturin"]\nbuild-backend = "maturin"\n[project]\nname = "pkg"\n')
    _write_node_project(tmp_path, "npm/pkg")
    write(tmp_path, "website/package.json", '{"name": "docs", "private": true}\n')
    write(tmp_path, "website/docs/index.md", "# Docs\n")
    base = commit(tmp_path)
    graph = WorkflowGraph(tmp_path, base)
    assert graph.package_lanes(PackageKind.PYTHON) == set()
    assert graph.package_lanes(PackageKind.NODE) == {"tarball"}

    config = _single_lane_config(tmp_path, "tarball", inputs=["npm/pkg/README.md"])
    # Unrelated docs, private site manifest, and nested Python manifest edits must not trigger tarball.
    for path, content in [
        ("website/docs/index.md", "# Updated\n"),
        ("website/package.json", '{"name": "docs", "version": "0.1.0", "private": true}\n'),
        ("pypi/pyproject.toml", '# touch\n[build-system]\nrequires = ["maturin"]\nbuild-backend = "maturin"\n[project]\nname = "pkg"\n'),
    ]:
        write(tmp_path, path, content)
        head = commit(tmp_path)
        result = plan_work(tmp_path, config, base, head, rules=[])
        assert result.lanes == {"tarball": False}, result.lane_reasons
        base = head

    # Positive control: editing an npm package file still selects the tarball lane via `npm pack`.
    write(tmp_path, "npm/pkg/lib/index.js", "module.exports = 2;\n")
    result = plan_work(tmp_path, config, base, commit(tmp_path), rules=[])
    assert result.lanes == {"tarball": True}, result.lane_reasons
    assert result.lane_reasons["tarball"] == ["package input: npm/pkg/lib/index.js (npm/pkg/package.json)"]


POLYGLOT_CI = """\
name: CI
on: [pull_request]
jobs:
  select-tests:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{ steps.plan.outputs.lanes }}
    steps:
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
  wheel:
    needs: select-tests
    if: ${{ fromJSON(needs.select-tests.outputs.lanes).wheel }}
    runs-on: ubuntu-latest
    steps:
      - run: uv build
  tarball:
    needs: select-tests
    if: ${{ fromJSON(needs.select-tests.outputs.lanes).tarball }}
    runs-on: ubuntu-latest
    steps:
      - working-directory: npm/pkg
        run: yarn pack --dry-run
"""


@uv
@npm
def test_polyglot_repo_isolates_python_and_node_package_lanes(tmp_path):
    """Python and Node package lanes resolve independently and isolate fallback failures by ecosystem."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    write(tmp_path, ".github/workflows/ci.yml", POLYGLOT_CI)
    _write_python_project(tmp_path)
    _write_node_project(tmp_path, "npm/pkg")
    write(tmp_path, "docs/guide.md", "# Guide\n")
    base = commit(tmp_path)
    config = reviewed(
        tmp_path,
        LaneConfig(
            graph=ImpactConfig(module_roots=["src", "."], test_roots=["."]),
            lanes={"wheel": Lane(inputs=["pyproject.toml"]), "tarball": Lane(inputs=["npm/pkg/README.md"])},
        ),
    )

    write(tmp_path, "src/sample/__init__.py", "VALUE = 2\n")
    py_edit = commit(tmp_path)
    assert plan_work(tmp_path, config, base, py_edit).lanes == {"wheel": True, "tarball": False}

    write(tmp_path, "npm/pkg/lib/index.js", "module.exports = 2;\n")
    npm_edit = commit(tmp_path)
    assert plan_work(tmp_path, config, py_edit, npm_edit).lanes == {"wheel": False, "tarball": True}

    write(tmp_path, "docs/guide.md", "# Updated\n")
    docs_edit = commit(tmp_path)
    assert plan_work(tmp_path, config, npm_edit, docs_edit).lanes == {"wheel": False, "tarball": False}

    # Positive conservative control: breaking the Python build falls back ONLY on the Python lane.
    write(tmp_path, "pyproject.toml", PYPROJECT.format(backend="no_such_backend.build"))
    broken_base = commit(tmp_path)
    write(tmp_path, "docs/guide.md", "# Updated again\n")
    result = plan_work(tmp_path, config, broken_base, commit(tmp_path))
    assert result.lanes == {"wheel": True, "tarball": False}, result.lane_reasons
    assert result.lane_reasons["wheel"][0].startswith("full-suite fallback: package inputs unavailable")


@uv
@pytest.mark.parametrize(
    "steps",
    [
        (
            "      - uses: actions/checkout@v7\n"
            "        with:\n"
            "          repository: ${{ github.event.pull_request.head.repo.full_name }}\n"
            "          path: pr\n"
            "      - working-directory: pr\n"
            "        run: uv build"
        ),
        (
            "      - uses: actions/checkout@v7\n"
            "        with:\n"
            "          repository: example/tool\n"
            "          path: tool\n"
            "      - run: |\n"
            "          cd tool\n"
            "          make\n"
            '          cd "$GITHUB_WORKSPACE"\n'
            "          uv build"
        ),
    ],
)
def test_self_checkout_and_directory_hops_keep_python_package_coverage(tmp_path, steps):
    workflow = CI.replace("      - run: {build}", steps)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    write(tmp_path, ".github/workflows/ci.yml", workflow)
    _write_python_project(tmp_path)
    base = commit(tmp_path)
    config = _single_lane_config(tmp_path, inputs=["pyproject.toml"])
    write(tmp_path, "src/sample/__init__.py", "VALUE = 2\n")
    result = plan_work(tmp_path, config, base, commit(tmp_path))
    assert result.lanes == {"package": True}, result.lane_reasons


@npm
def test_self_checkout_keeps_bun_pm_pack_coverage(tmp_path):
    steps = (
        "      - uses: actions/checkout@v7\n"
        "        with:\n"
        "          repository: ${{ github.repository }}\n"
        "          path: source\n"
        "      - working-directory: source\n"
        "        run: bun pm pack"
    )
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    write(tmp_path, ".github/workflows/ci.yml", CI.replace("      - run: {build}", steps))
    _write_node_project(tmp_path)
    base = commit(tmp_path)
    config = _single_lane_config(tmp_path, inputs=["pyproject.toml"])
    write(tmp_path, "package.json", '{"name": "pkg", "version": "1.0.1", "files": ["lib"]}\n')
    result = plan_work(tmp_path, config, base, commit(tmp_path))
    assert result.lanes == {"package": True}, result.lane_reasons


@uv
@npm
@pytest.mark.parametrize("indirect", ["script", "composite", "reusable"])
def test_indirect_python_builds_propagate_package_kinds(tmp_path, indirect):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    if indirect == "script":
        steps = "      - run: npm pack\n      - run: bash scripts/build.sh"
        write(tmp_path, ".github/workflows/ci.yml", CI.replace("      - run: {build}", steps))
        write(tmp_path, "scripts/build.sh", "#!/usr/bin/env bash\nuv build\n")
    elif indirect == "composite":
        steps = "      - run: npm pack\n      - uses: ./actions/build-wheel"
        write(tmp_path, ".github/workflows/ci.yml", CI.replace("      - run: {build}", steps))
        write(
            tmp_path,
            "actions/build-wheel/action.yml",
            "runs:\n  using: composite\n  steps:\n    - shell: bash\n      run: uv build\n",
        )
    else:
        caller = CI.replace(
            "    runs-on: ubuntu-latest\n    steps:\n      - run: {build}",
            "    uses: ./.github/workflows/build.yml",
        )
        write(tmp_path, ".github/workflows/ci.yml", caller)
        write(
            tmp_path,
            ".github/workflows/build.yml",
            "on: workflow_call\njobs:\n  wheel:\n    runs-on: ubuntu-latest\n    steps:\n      - run: uv build\n",
        )
    _write_python_project(tmp_path)
    _write_node_project(tmp_path)
    base = commit(tmp_path)
    config = _single_lane_config(tmp_path, inputs=["pyproject.toml"])
    write(tmp_path, "src/sample/__init__.py", "VALUE = 2\n")
    result = plan_work(tmp_path, config, base, commit(tmp_path))
    assert result.lanes == {"package": True}, result.lane_reasons

    # Broken backend must still fall back conservatively when the build runs indirectly.
    write(tmp_path, "pyproject.toml", PYPROJECT.format(backend="no_such_backend.build"))
    broken_base = commit(tmp_path)
    write(tmp_path, "docs/guide.md", "# Docs\n")
    fallback = plan_work(tmp_path, config, broken_base, commit(tmp_path))
    assert fallback.lanes == {"package": True}, fallback.lane_reasons
    assert any(r.startswith("full-suite fallback: package inputs unavailable") for r in fallback.lane_reasons["package"])


@npm
def test_deleted_private_and_missing_node_manifests_stay_conservative(tmp_path):
    # 1. Deleting root package.json beside a valid Python package still runs the npm pack lane.
    repository(tmp_path, build="npm pack")
    _write_python_project(tmp_path)
    _write_node_project(tmp_path)
    base = commit(tmp_path)
    config = _single_lane_config(tmp_path, inputs=["npm/README.md"])
    (tmp_path / "package.json").unlink()
    deleted_head = commit(tmp_path)
    deleted_result = plan_work(tmp_path, config, base, deleted_head, rules=[])
    assert deleted_result.lanes == {"package": True}, deleted_result.lane_reasons
    assert "package manifest deleted: package.json" in deleted_result.lane_reasons["package"]

    # 2. Missing package.json with an unrelated edit falls back conservatively.
    write(tmp_path, "docs/guide.md", "# Docs\n")
    missing_result = plan_work(tmp_path, config, deleted_head, commit(tmp_path), rules=[])
    assert missing_result.lanes == {"package": True}, missing_result.lane_reasons
    assert missing_result.lane_reasons["package"][0].startswith("full-suite fallback: package inputs unavailable")

    # 3. Private package.json targeted by npm pack is listed via `npm pack --dry-run`.
    _write_node_project(tmp_path, private=True)
    private_base = commit(tmp_path)
    write(tmp_path, "package.json", '{"name": "pkg", "version": "1.0.1", "private": true, "files": ["lib"]}\n')
    private_edit = commit(tmp_path)
    assert plan_work(tmp_path, config, private_base, private_edit, rules=[]).lanes == {"package": True}
    write(tmp_path, "docs/guide.md", "# Updated docs\n")
    assert plan_work(tmp_path, config, private_edit, commit(tmp_path), rules=[]).lanes == {"package": False}


@uv
@npm
def test_js_scripts_and_npm_prepack_propagate_package_kinds(tmp_path):
    # 1. Python job + JS script invoking `npm publish` selects Node package inputs (CA Round 2 #1).
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    steps = "      - run: uv build\n      - run: node scripts/p.mjs"
    write(tmp_path, ".github/workflows/ci.yml", CI.replace("      - run: {build}", steps))
    write(tmp_path, "scripts/p.mjs", "import { execSync } from 'node:child_process';\nexecSync('npm publish');\n")
    _write_python_project(tmp_path)
    _write_node_project(tmp_path)
    base = commit(tmp_path)
    config = _single_lane_config(tmp_path, inputs=["pyproject.toml"])
    write(tmp_path, "lib/index.js", "module.exports = 2;\n")
    assert plan_work(tmp_path, config, base, commit(tmp_path)).lanes == {"package": True}

    # 2. Node job + JS script invoking `uv build` selects Python wheel inputs (GV Round 2 #2).
    steps = "      - run: npm pack\n      - run: node scripts/build.js"
    write(tmp_path, ".github/workflows/ci.yml", CI.replace("      - run: {build}", steps))
    write(tmp_path, "scripts/build.js", "const { execSync } = require('child_process');\nexecSync('uv build');\n")
    base = commit(tmp_path)
    write(tmp_path, "src/sample/__init__.py", "VALUE = 2\n")
    assert plan_work(tmp_path, config, base, commit(tmp_path)).lanes == {"package": True}

    # 3. `npm pack` whose `package.json` `prepack` script builds a wheel selects Python wheel inputs (GV Round 2 #2).
    write(tmp_path, ".github/workflows/ci.yml", CI.replace("{build}", "npm pack"))
    write(
        tmp_path,
        "package.json",
        '{"name": "pkg", "version": "1.0.0", "files": ["lib"], "scripts": {"prepack": "uv build --wheel && cp dist/*.whl lib/"}}\n',
    )
    base = commit(tmp_path)
    write(tmp_path, "src/sample/__init__.py", "VALUE = 3\n")
    assert plan_work(tmp_path, config, base, commit(tmp_path)).lanes == {"package": True}


@uv
@npm
def test_self_checkout_resolves_indirect_script_and_private_root_manifest(tmp_path):
    """Self-checkout under `path: source` resolves root scripts and root package.json (GV Round 2 #1, #3)."""
    steps = (
        "      - uses: actions/checkout@v7\n"
        "        with:\n"
        "          repository: ${{ github.repository }}\n"
        "          path: source\n"
        "      - working-directory: source\n"
        "        run: npm pack && bash scripts/build.sh"
    )
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    write(tmp_path, ".github/workflows/ci.yml", CI.replace("      - run: {build}", steps))
    write(tmp_path, "scripts/build.sh", "#!/usr/bin/env bash\nuv build\n")
    _write_python_project(tmp_path)
    _write_node_project(tmp_path, private=True)
    _write_node_project(tmp_path, "public")
    base = commit(tmp_path)
    config = _single_lane_config(tmp_path, inputs=["Cargo.toml"])

    write(tmp_path, "src/sample/__init__.py", "VALUE = 2\n")
    py_head = commit(tmp_path)
    assert plan_work(tmp_path, config, base, py_head, rules=[]).lanes == {"package": True}

    write(tmp_path, "package.json", '{"name": "pkg", "version": "1.0.1", "private": true, "files": ["lib"]}\n')
    assert plan_work(tmp_path, config, py_head, commit(tmp_path), rules=[]).lanes == {"package": True}


@npm
@pytest.mark.parametrize("wrapper", ["script", "composite", "arg"])
def test_private_node_target_beside_public_package_works_through_wrappers(tmp_path, wrapper):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    target_dir = "app" if wrapper == "arg" else ""
    if wrapper == "script":
        write(tmp_path, ".github/workflows/ci.yml", CI.replace("{build}", "bash scripts/pack.sh"))
        write(tmp_path, "scripts/pack.sh", "#!/usr/bin/env bash\nnpm pack\n")
    elif wrapper == "composite":
        write(tmp_path, ".github/workflows/ci.yml", CI.replace("      - run: {build}", "      - uses: ./actions/pack"))
        write(
            tmp_path,
            "actions/pack/action.yml",
            "runs:\n  using: composite\n  steps:\n    - shell: bash\n      run: npm pack\n",
        )
    else:
        write(tmp_path, ".github/workflows/ci.yml", CI.replace("{build}", "npm pack ./app"))
    _write_node_project(tmp_path, target_dir, private=True)
    _write_node_project(tmp_path, "public")
    base = commit(tmp_path)
    config = _single_lane_config(tmp_path, inputs=["Cargo.toml"])
    prefix = f"{target_dir}/" if target_dir else ""

    write(tmp_path, f"{prefix}package.json", '{"name": "pkg", "version": "1.0.1", "private": true, "files": ["lib"]}\n')
    manifest_head = commit(tmp_path)
    assert plan_work(tmp_path, config, base, manifest_head, rules=[]).lanes == {"package": True}

    write(tmp_path, f"{prefix}lib/index.js", "module.exports = 2;\n")
    assert plan_work(tmp_path, config, manifest_head, commit(tmp_path), rules=[]).lanes == {"package": True}


@npm
def test_missing_root_manifest_beside_public_package_falls_back(tmp_path):
    repository(tmp_path, build="npm pack")
    _write_node_project(tmp_path, "public")
    write(tmp_path, "docs/guide.md", "# Guide\n")
    base = commit(tmp_path)
    config = _single_lane_config(tmp_path, inputs=["Cargo.toml"])
    write(tmp_path, "docs/guide.md", "# Changed\n")
    result = plan_work(tmp_path, config, base, commit(tmp_path), rules=[])
    assert result.lanes == {"package": True}, result.lane_reasons
    assert "package.json not found" in result.lane_reasons["package"][0]


def test_dynamic_matrix_foreign_checkout_is_ignored_by_lane_inference(tmp_path):
    from ci_esta.testing.lane_inference import infer_lanes

    steps = (
        "      - uses: actions/checkout@v7\n"
        "        with:\n"
        "          repository: ${{ matrix.repo }}\n"
        "          path: down\n"
        "      - working-directory: down\n"
        "        run: pytest"
    )
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    write(tmp_path, ".github/workflows/ci.yml", CI.replace("      - run: {build}", steps))
    write(tmp_path, "tests/test_it.py", "def test_it(): pass\n")
    base = commit(tmp_path)
    assert infer_lanes(tmp_path, base, base).lanes["package"].roots == []


def test_python_script_docstring_does_not_classify_as_package_build(tmp_path):
    repository(tmp_path, build="python scripts/check.py")
    write(tmp_path, "scripts/check.py", '"""Explains how uv build works."""\nprint("ok")\n')
    write(tmp_path, "pypi/pyproject.toml", PYPROJECT.format(backend="no_such_backend.build"))
    write(tmp_path, "docs/guide.md", "# Guide\n")
    base = commit(tmp_path)
    assert WorkflowGraph(tmp_path, base).package_lanes() == set()
    write(tmp_path, "docs/guide.md", "# Changed\n")
    result = plan_work(tmp_path, _single_lane_config(tmp_path, inputs=["Cargo.toml"]), base, commit(tmp_path), rules=[])
    assert result.lanes == {"package": False}, result.lane_reasons


@npm
@pytest.mark.parametrize(
    "steps",
    [
        "      - run: cd dist && npm publish",
        "      - working-directory: dist\n        run: npm publish",
        (
            "      - uses: actions/checkout@v7\n"
            "        with:\n"
            "          repository: other/tool\n"
            "          path: tool\n"
            "      - working-directory: tool\n"
            "        run: npm pack"
        ),
        (
            "      - uses: actions/checkout@v7\n"
            "        with:\n"
            "          repository: ${{ matrix.repo }}\n"
            "          path: tool\n"
            "      - working-directory: tool\n"
            "        run: npm pack"
        ),
        '      - run: cd "$GITHUB_WORKSPACE/app" && npm pack',
        '      - run: for d in app/*; do (cd "$d" && npm publish); done',
        "      - run: node scripts/pub.mjs",
    ],
)
def test_untracked_foreign_or_dynamic_node_dirs_do_not_false_fallback(tmp_path, steps):
    """Untracked, foreign, dynamic-`cd`, and JS `cwd` Node pack jobs skip unrelated docs edits (CA Round 3 #1)."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    write(tmp_path, ".github/workflows/ci.yml", CI.replace("      - run: {build}", steps))
    write(
        tmp_path,
        "scripts/pub.mjs",
        "import { execSync } from 'node:child_process';\nexecSync('npm publish', { cwd: 'app' });\n",
    )
    _write_node_project(tmp_path, "app")
    write(tmp_path, "docs/guide.md", "# Guide\n")
    base = commit(tmp_path)
    config = _single_lane_config(tmp_path, inputs=["Cargo.toml"])
    write(tmp_path, "docs/guide.md", "# Updated\n")
    result = plan_work(tmp_path, config, base, commit(tmp_path), rules=[])
    assert result.lanes == {"package": False}, result.lane_reasons


@uv
@npm
def test_self_checkout_fallback_expr_and_local_action_propagate_python_build(tmp_path):
    """Self-checkout `head.repo.full_name || github.repository` and `./source/actions/w` keep wheel coverage."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    _write_python_project(tmp_path)
    _write_node_project(tmp_path)
    write(tmp_path, "scripts/b.sh", "#!/usr/bin/env bash\nuv build\n")
    write(
        tmp_path,
        "actions/w/action.yml",
        "runs:\n  using: composite\n  steps:\n    - shell: bash\n      run: uv build\n",
    )
    # 1. `repository: ${{ github.event.pull_request.head.repo.full_name || github.repository }}` + script.
    steps = (
        "      - uses: actions/checkout@v7\n"
        "        with:\n"
        "          repository: ${{ github.event.pull_request.head.repo.full_name || github.repository }}\n"
        "          path: source\n"
        "      - working-directory: source\n"
        "        run: npm pack && bash scripts/b.sh"
    )
    write(tmp_path, ".github/workflows/ci.yml", CI.replace("      - run: {build}", steps))
    base = commit(tmp_path)
    config = _single_lane_config(tmp_path, inputs=["Cargo.toml"])
    write(tmp_path, "src/sample/__init__.py", "VALUE = 2\n")
    assert plan_work(tmp_path, config, base, commit(tmp_path), rules=[]).lanes == {"package": True}

    # 2. Self-checkout `path: source` + `uses: ./source/actions/w` running `uv build`.
    steps = (
        "      - uses: actions/checkout@v7\n"
        "        with:\n"
        "          path: source\n"
        "      - working-directory: source\n"
        "        run: npm pack\n"
        "      - uses: ./source/actions/w"
    )
    write(tmp_path, ".github/workflows/ci.yml", CI.replace("      - run: {build}", steps))
    base = commit(tmp_path)
    write(tmp_path, "src/sample/__init__.py", "VALUE = 3\n")
    assert plan_work(tmp_path, config, base, commit(tmp_path), rules=[]).lanes == {"package": True}


@uv
@npm
def test_named_npm_scripts_and_lifecycle_script_files_select_package_lane(tmp_path):
    """Named scripts (`prepack: npm run wheel`) and lifecycle-invoked scripts stay covered (CA #2, GV #1)."""
    repository(tmp_path, build="npm pack")
    _write_python_project(tmp_path)
    write(tmp_path, "lib/index.js", "module.exports = 1;\n")
    write(tmp_path, "scripts/pack.sh", "#!/usr/bin/env bash\necho pack\n")
    write(
        tmp_path,
        "package.json",
        '{"name": "pkg", "version": "1.0.0", "files": ["lib"], '
        '"scripts": {"prepack": "npm run wheel && bash scripts/pack.sh", '
        '"wheel": "uv build --wheel && cp dist/*.whl lib/", '
        '"cycle-a": "npm run cycle-b", "cycle-b": "npm run cycle-a"}}\n',
    )
    base = commit(tmp_path)
    config = _single_lane_config(tmp_path, inputs=["Cargo.toml"])

    write(tmp_path, "src/sample/__init__.py", "VALUE = 2\n")
    py_head = commit(tmp_path)
    assert plan_work(tmp_path, config, base, py_head, rules=[]).lanes == {"package": True}

    write(tmp_path, "scripts/pack.sh", "#!/usr/bin/env bash\necho changed\n")
    assert plan_work(tmp_path, config, py_head, commit(tmp_path), rules=[]).lanes == {"package": True}


@uv
@npm
def test_multiple_and_missing_positional_npm_pack_targets(tmp_path):
    """`npm pack ./public .`, `npm pack ./public ./app`, and `npm pack ./absent` handle every target (GV Round 3 #2)."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    _write_python_project(tmp_path)
    _write_node_project(tmp_path, "public")
    _write_node_project(tmp_path, "app", private=True)
    write(tmp_path, "lib/index.js", "module.exports = 1;\n")
    write(
        tmp_path,
        "package.json",
        '{"name": "root", "version": "1.0.0", "files": ["lib"], "scripts": {"prepack": "uv build --wheel"}}\n',
    )
    write(tmp_path, "docs/guide.md", "# Guide\n")
    # 1. `npm pack ./public .` keeps root's `prepack` wheel coverage.
    write(tmp_path, ".github/workflows/ci.yml", CI.replace("{build}", "npm pack ./public ."))
    base = commit(tmp_path)
    config = _single_lane_config(tmp_path, inputs=["Cargo.toml"])
    write(tmp_path, "src/sample/__init__.py", "VALUE = 2\n")
    assert plan_work(tmp_path, config, base, commit(tmp_path), rules=[]).lanes == {"package": True}

    # 2. `npm pack ./public ./app` covers private `app` alongside public `public`.
    write(tmp_path, ".github/workflows/ci.yml", CI.replace("{build}", "npm pack ./public ./app"))
    base = commit(tmp_path)
    write(tmp_path, "app/lib/index.js", "module.exports = 2;\n")
    assert plan_work(tmp_path, config, base, commit(tmp_path), rules=[]).lanes == {"package": True}

    # 3. `npm pack ./absent` falls back instead of silently using the root manifest.
    write(tmp_path, ".github/workflows/ci.yml", CI.replace("{build}", "npm pack ./absent"))
    base = commit(tmp_path)
    write(tmp_path, "docs/guide.md", "# Changed\n")
    result = plan_work(tmp_path, config, base, commit(tmp_path), rules=[])
    assert result.lanes == {"package": True}, result.lane_reasons
    assert "absent/package.json: package.json not found" in result.lane_reasons["package"][0]
