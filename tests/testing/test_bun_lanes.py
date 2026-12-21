"""Bun tests reach lanes through Bun's module graph, on real Git commits and a real Bun."""

import shutil
import subprocess
from pathlib import Path

import pytest
from pytest_selective.ci import Lane, LaneConfig
from pytest_selective.impact_models import ImpactConfig

from ci_esta.testing.bun.graph import failure
from ci_esta.testing.bun.models import SelectionRequest
from ci_esta.testing.bun.selection import plan_affected_tests
from ci_esta.testing.work_plan import plan_work
from tests.testing.git_repo import commit, write

pytestmark = pytest.mark.skipif(
    shutil.which("bun") is None, reason="native Bun planning runs in the required Runtime contracts job"
)

TEST = "import {{ expect, test }} from 'bun:test';\n{imports}\ntest('works', () => expect(1).toBe(1));\n"


def lanes() -> LaneConfig:
    return LaneConfig(
        graph=ImpactConfig(module_roots=["."], test_roots=["tests"]),
        lanes={"unit": Lane(roots=["tests/unit"]), "feature": Lane(roots=["tests/feature"])},
        global_inputs=["uv.lock"],
    )


@pytest.fixture
def repository(tmp_path: Path) -> tuple[Path, str]:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    write(tmp_path, "package.json", '{"name": "sample", "private": true}\n')
    write(tmp_path, "src/a.ts", "export const a = 1;\n")
    write(tmp_path, "src/b.ts", "import { a } from './a';\nexport const b = a + 1;\n")
    write(tmp_path, "tests/unit/a.test.ts", TEST.format(imports="import { a } from '../../src/a';"))
    write(
        tmp_path,
        "tests/feature/b.test.ts",
        TEST.format(
            imports="import { b } from '../../src/b';\nimport notes from '../../fixtures/notes.md' with { type: 'text' };"
        ),
    )
    write(tmp_path, "fixtures/notes.md", "# Read by the feature test\n")
    write(tmp_path, "fixtures/other.md", "# Read by nothing\n")
    write(tmp_path, "README.md", "# Sample\n")
    return tmp_path, commit(tmp_path)


@pytest.mark.parametrize(
    ("path", "content", "expected"),
    [
        # Nothing bundles these, so they select nothing.
        ("README.md", "# Changed\n", {"unit": False, "feature": False}),
        ("fixtures/other.md", "# Changed\n", {"unit": False, "feature": False}),
        # Imports and text imports, followed transitively.
        ("src/a.ts", "export const a = 2;\n", {"unit": True, "feature": True}),
        ("src/b.ts", "import { a } from './a';\nexport const b = a + 2;\n", {"unit": False, "feature": True}),
        ("fixtures/notes.md", "# Changed\n", {"unit": False, "feature": True}),
        # Bun's environment reaches every Bun lane.
        ("package.json", '{"name": "sample", "private": false}\n', {"unit": True, "feature": True}),
    ],
)
def test_bun_tests_reach_lanes_through_the_module_graph(repository, path, content, expected):
    repo, base = repository
    write(repo, path, content)
    result = plan_work(repo, lanes(), base, commit(repo))
    assert result.lanes == expected, result.lane_reasons


@pytest.fixture
def application(tmp_path: Path) -> tuple[Path, str]:
    """A Vite-style Bun workspace without node_modules: aliases, query imports, workspaces, preloads."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    write(tmp_path, "package.json", '{"name": "sample", "private": true, "workspaces": ["packages/*"]}\n')
    write(tmp_path, "tsconfig.json", '{"compilerOptions": {"paths": {"@lib/*": ["./src/*"]}}}\n')
    write(tmp_path, "bunfig.toml", '[test]\npreload = ["./setup.ts"]\n')
    write(tmp_path, "scripts/bunfig.ci.toml", '[test]\npreload = "./ci-setup.ts"\n')
    write(tmp_path, "scripts/ci-setup.ts", "globalThis.ci = true;\n")
    # The preload reaches a workspace package by name, which only a node_modules link resolves at runtime.
    write(tmp_path, "setup.ts", "import { kit } from '@sample/kit/setup';\nglobalThis.kit = kit;\n")
    write(tmp_path, "packages/kit/package.json", '{"name": "@sample/kit", "private": true}\n')
    write(tmp_path, "packages/kit/setup.ts", "export const kit = 1;\n")
    write(tmp_path, "packages/kit/format.ts", "export const format = (value: number) => `${value}`;\n")
    write(tmp_path, "src/alias.ts", "export const alias = 1;\n")
    for name in ("lazy", "side"):
        write(tmp_path, f"src/{name}.ts", f"export const {name} = 1;\n")
    write(tmp_path, "src/legacy.cjs", "module.exports = 1;\n")
    # Generated code is untracked, but what it imports still reaches the tests that import it.
    write(tmp_path, ".gitignore", "src/generated.ts\n")
    write(tmp_path, "src/generated.ts", "export { routes } from './routes';\n")
    write(tmp_path, "src/routes.ts", "export const routes = [];\n")
    write(tmp_path, "src/style.css", ".stage { color: red; }\n")
    write(tmp_path, "src/icon.svg", "<svg xmlns='http://www.w3.org/2000/svg'/>\n")
    # Both tests import `@lib/alias`, which Bun 1.3 then names only by its specifier.
    write(
        tmp_path,
        "tests/unit/assets.test.ts",
        TEST.format(
            imports="import { alias } from '@lib/alias';\nimport css from '../../src/style.css?raw';\n"
            "import { format } from '@sample/kit/format';\nconst legacy = require('../../src/legacy.cjs');\n"
            "import { routes } from '../../src/generated';"
        ),
    )
    write(
        tmp_path,
        "tests/feature/alias.test.ts",
        TEST.format(
            imports="import { alias } from '@lib/alias';\nimport Icon from '@lib/icon.svg?react';\n"
            "import '../../src/side';\nconst { lazy } = await import('../../src/lazy');"
        ),
    )
    return tmp_path, commit(tmp_path)


@pytest.mark.parametrize(
    ("path", "content", "expected"),
    [
        # A tsconfig `paths` alias, imported by both tests.
        ("src/alias.ts", "export const alias = 2;\n", {"unit": True, "feature": True}),
        # Query-suffixed imports name the file without the query, relative or aliased.
        ("src/style.css", ".stage { color: blue; }\n", {"unit": True, "feature": False}),
        ("src/icon.svg", "<svg xmlns='http://www.w3.org/2000/svg' width='1'/>\n", {"unit": False, "feature": True}),
        # A workspace package imported by name, with no node_modules link.
        ("packages/kit/format.ts", "export const format = String;\n", {"unit": True, "feature": False}),
        # `require`, side-effect and dynamic imports are edges too.
        ("src/legacy.cjs", "module.exports = 2;\n", {"unit": True, "feature": False}),
        ("src/side.ts", "export const side = 2;\n", {"unit": False, "feature": True}),
        ("src/lazy.ts", "export const lazy = 2;\n", {"unit": False, "feature": True}),
        ("src/routes.ts", "export const routes = [1];\n", {"unit": True, "feature": False}),
        # A preload runs before every test, so it and everything it bundles reach every Bun lane.
        ("setup.ts", "globalThis.kit = 2;\n", {"unit": True, "feature": True}),
        ("packages/kit/setup.ts", "export const kit = 2;\n", {"unit": True, "feature": True}),
        ("scripts/ci-setup.ts", "globalThis.ci = false;\n", {"unit": True, "feature": True}),
        # Any Bun configuration, including one a lane passes with `--config`.
        ("scripts/bunfig.ci.toml", "[test]\n", {"unit": True, "feature": True}),
    ],
)
def test_repository_imports_bun_resolves_without_node_modules(application, path, content, expected):
    repo, base = application
    write(repo, path, content)
    result = plan_work(repo, lanes(), base, commit(repo))
    assert result.lanes == expected, result.lane_reasons
    assert not any("fallback" in reason for reasons in result.lane_reasons.values() for reason in reasons)


def test_evidence_names_the_preload_and_what_it_bundles(application):
    repo, base = application
    write(repo, "packages/kit/setup.ts", "export const kit = 2;\n")
    result = plan_work(repo, lanes(), base, commit(repo))
    assert "Bun test preload: setup.ts (bundles packages/kit/setup.ts)" in result.lane_reasons["unit"]
    assert result.selected == ["tests/feature/alias.test.ts", "tests/unit/assets.test.ts"]


def test_evidence_names_the_test_and_what_it_bundles(repository):
    repo, base = repository
    write(repo, "fixtures/notes.md", "# Changed\n")
    result = plan_work(repo, lanes(), base, commit(repo))
    assert "affected Bun test: tests/feature/b.test.ts (bundles fixtures/notes.md)" in result.lane_reasons["feature"]
    assert result.selected == ["tests/feature/b.test.ts"]
    assert "0 test files" not in result.reason


def test_a_deleted_bun_test_still_runs_its_lane(repository):
    repo, base = repository
    (repo / "tests/unit/a.test.ts").unlink()
    assert plan_work(repo, lanes(), base, commit(repo)).lanes["unit"] is True


@pytest.mark.parametrize("broken", ["import", "query import", "preload", "executable"])
def test_a_graph_bun_cannot_build_runs_every_bun_lane(repository, broken):
    repo, base = repository
    if broken == "import":
        write(repo, "src/b.ts", "import { gone } from './missing';\nexport const b = gone;\n")
    elif broken == "query import":
        write(repo, "src/b.ts", "import gone from './missing.css?raw';\nexport const b = gone;\n")
    elif broken == "preload":
        write(repo, "bunfig.toml", '[test]\npreload = ["./missing-setup.ts"]\n')
        # Committed before the base, so the preload, not a changed configuration, is what fails.
        base = commit(repo)
        write(repo, "src/b.ts", "export const b = 3;\n")
    else:
        write(repo, "src/a.ts", "export const a = 3;\n")
    head = commit(repo)
    result = plan_work(repo, lanes(), base, head, bun="no-such-bun" if broken == "executable" else "bun")
    assert result.lanes == {"unit": True, "feature": True}
    assert all("Bun module graph unavailable" in reasons[0] for reasons in result.lane_reasons.values())
    assert result.selected == []


@pytest.fixture
def react_native(tmp_path: Path) -> tuple[Path, str]:
    """A React Native-style app without node_modules: platform files, local modules, package paths."""
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    write(tmp_path, "package.json", '{"name": "app", "private": true, "dependencies": {"stats": "./modules/stats"}}\n')
    # Bun warns that it does not support `moduleSuffixes`, and its resolver ignores them.
    write(
        tmp_path,
        "tsconfig.json",
        '{\n  // JSONC, as tsconfig allows\n  "compilerOptions": {\n    "paths": {"@/*": ["./src/*"]},\n'
        '    "moduleSuffixes": [".ios", ".android", ".native", ""],\n  },\n}\n',
    )
    write(tmp_path, "modules/stats/package.json", '{"name": "stats", "main": "src/index.ts"}\n')
    write(tmp_path, "modules/stats/src/index.ts", "export const stats = 1;\n")
    # Each platform has its own file, and no unsuffixed one exists.
    for platform in ("ios", "android"):
        write(tmp_path, f"src/auth/Signin.provider.{platform}.ts", f"export const provider = '{platform}';\n")
        write(tmp_path, f"src/video/view/index.{platform}.tsx", f"export const View = '{platform}';\n")
    write(
        tmp_path, "src/auth/login.ts", "import { provider } from './Signin.provider';\nexport const login = provider;\n"
    )
    # An aliased platform import, which Bun would otherwise keep external and drop.
    write(tmp_path, "src/video/track.ts", "import { View } from '@/video/view';\nexport const track = View;\n")
    # A path into an uninstalled package's sources.
    write(
        tmp_path,
        "src/chart.ts",
        "import { line } from '../node_modules/chart-kit/src/line';\nexport const chart = line;\n",
    )
    # A computed `require`, for which Bun records a `bun:wrap` import.
    write(tmp_path, "src/load.ts", "export const load = (name: string) => require(name);\n")
    # This fixture exports the function without invoking it; no repository input is read.
    write(tmp_path, "src/load.ts.gv-dependency.yaml", "dependencies: []\n")
    # Two tests share `[dir]/[name]`: Bun's default output naming gives both the same path.
    write(
        tmp_path,
        "tests/unit/login.contract.test.ts",
        TEST.format(imports="import { login } from '../../src/auth/login';\nexport const used = login;"),
    )
    write(
        tmp_path,
        "tests/unit/login.contract.test.tsx",
        TEST.format(imports="import { track } from '../../src/video/track';\nexport const used = track;"),
    )
    write(
        tmp_path,
        "tests/feature/stats.test.ts",
        TEST.format(
            imports="import { stats } from 'stats';\nimport { chart } from '../../src/chart';\n"
            "import { load } from '../../src/load';\nexport const used = [stats, chart, load];"
        ),
    )
    write(tmp_path, "README.md", "# App\n")
    return tmp_path, commit(tmp_path)


@pytest.mark.parametrize(
    ("path", "content", "expected"),
    [
        # Every platform variant of a `moduleSuffixes` import, of a file or a directory's index.
        ("src/auth/Signin.provider.ios.ts", "export const provider = 'iOS';\n", {"unit": True, "feature": False}),
        ("src/auth/Signin.provider.android.ts", "export const provider = 'A';\n", {"unit": True, "feature": False}),
        ("src/video/view/index.android.tsx", "export const View = 'A';\n", {"unit": True, "feature": False}),
        # A local dependency imported by name, with no node_modules link.
        ("modules/stats/src/index.ts", "export const stats = 2;\n", {"unit": False, "feature": True}),
        # Modules importing a package path and the `bun:wrap` built-in are ordinary edges.
        ("src/chart.ts", "export const chart = 2;\n", {"unit": False, "feature": True}),
        (
            "src/load.ts",
            "export const load = (name: string) => require(String(name));\n",
            {"unit": False, "feature": True},
        ),
        # Nothing imports it; this also needs the whole graph, the same-stem tests included, to build.
        ("README.md", "# Changed\n", {"unit": False, "feature": False}),
    ],
)
def test_react_native_imports_reach_lanes_without_node_modules(react_native, path, content, expected):
    repo, base = react_native
    write(repo, path, content)
    result = plan_work(repo, lanes(), base, commit(repo))
    assert result.lanes == expected, result.lane_reasons
    assert not any("fallback" in reason for reasons in result.lane_reasons.values() for reason in reasons)


def test_a_failed_graph_names_the_error_not_the_warning_before_it(react_native):
    repo, base = react_native
    write(repo, "src/auth/login.ts", "import { gone } from './missing';\nexport const login = gone;\n")
    result = plan_work(repo, lanes(), base, commit(repo))
    [reason] = result.lane_reasons["unit"]
    assert reason.startswith("full-suite fallback: Bun module graph unavailable: error: ")
    assert "./missing" in reason, reason
    # On a large app, Bun also logs its `moduleSuffixes` warning, first: the reason skips it.
    stderr = (
        "warning: moduleSuffixes is not supported yet (tsconfig.json:24)\n"
        'error: Could not resolve: "./missing" (src/auth/login.ts:1)\n'
    )
    assert failure(subprocess.CalledProcessError(1, "bun", stderr=stderr)) == (
        'error: Could not resolve: "./missing" (src/auth/login.ts:1)'
    )
    # Bun's own output from before this formatting, and a crash with no error line.
    old = 'BuildMessage: moduleSuffixes is not supported yet\nResolveMessage: Could not resolve: "./missing"\n'
    assert (
        failure(subprocess.CalledProcessError(1, "bun", stderr=old)) == 'ResolveMessage: Could not resolve: "./missing"'
    )
    assert failure(subprocess.CalledProcessError(3, "bun", stderr="starting\nstep 1\nstep 2\nkilled\n")) == (
        "step 1 | step 2 | killed"
    )


def test_the_bun_environment_rule_can_be_switched_off(repository):
    from ci_esta.testing.lane_rules import effective

    repo, base = repository
    write(repo, "package.json", '{"name": "sample", "private": false}\n')
    head = commit(repo)
    assert plan_work(repo, lanes(), base, head).lanes == {"unit": True, "feature": True}
    rules = effective([], ["bun-environment"])
    assert plan_work(repo, lanes(), base, head, rules=rules).lanes == {"unit": False, "feature": False}


@pytest.mark.parametrize(
    "changed, expected",
    [
        ("src/unit.ts", {"unit": True, "feature": False}),
        ("src/integration.ts", {"unit": False, "feature": True}),
        ("src/shared.ts", {"unit": True, "feature": True}),
        ("README.md", {"unit": False, "feature": False}),
    ],
)
@pytest.mark.parametrize("delete", [False, True])
def test_bun_lanes_share_canonical_filename_membership(tmp_path, changed, expected, delete):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    for name in ("unit", "integration", "shared"):
        write(tmp_path, f"src/{name}.ts", "export const value = 1;\n")
    for name in ("unit", "integration"):
        write(
            tmp_path,
            f"tests/value.{name}.test.ts",
            TEST.format(imports=f"import {{ value }} from '../src/{name}'; import '../src/shared';"),
        )
    write(tmp_path, "README.md", "docs\n")
    config = LaneConfig(
        graph=ImpactConfig(module_roots=["."], test_roots=["tests"]),
        lanes={
            "unit": Lane(roots=["tests"], exclude_patterns=["*.integration.test.ts"]),
            "feature": Lane(roots=["tests"], test_patterns=["*.integration.test.ts"]),
        },
    )
    base = commit(tmp_path)
    if delete:
        (tmp_path / changed).unlink()
    else:
        write(tmp_path, changed, (tmp_path / changed).read_text() + "// changed\n")
    result = plan_work(tmp_path, config, base, commit(tmp_path))
    # An unresolved deleted source makes Bun's graph unavailable, so it retains both lanes.
    if delete and changed.startswith("src/"):
        assert all(result.lanes.values())
    else:
        assert result.lanes == expected, result.lane_reasons


@pytest.mark.parametrize("change", ["test", "delete", "dependency", "environment", "preload"])
def test_unclaimed_filtered_bun_test_cannot_silently_disappear(repository, change):
    repo, _ = repository
    config = lanes()
    config.lanes["unit"].exclude_patterns = ["*a.test.ts"]
    if change == "preload":
        write(repo, "bunfig.toml", '[test]\npreload = ["./setup.ts"]\n')
        write(repo, "setup.ts", "globalThis.ready = true;\n")
    base = commit(repo)
    if change == "delete":
        (repo / "tests/unit/a.test.ts").unlink()
    elif change == "dependency":
        write(repo, "src/a.ts", "export const a = 2;\n")
    elif change == "environment":
        write(repo, "package.json", '{"name": "changed"}\n')
    elif change == "preload":
        write(repo, "setup.ts", "globalThis.ready = false;\n")
    else:
        write(repo, "tests/unit/a.test.ts", TEST.format(imports="// changed"))
    result = plan_work(repo, config, base, commit(repo))
    assert all(result.lanes.values()), result.lane_reasons
    assert any("unmapped affected Bun test" in reason for reason in result.lane_reasons["unit"])


@pytest.mark.parametrize("path", ["fixtures/runtime.txt", "src/b.ts.gv-dependency.yaml"])
def test_portable_declarations_reach_only_the_readers_lane(repository, path):
    repo, _ = repository
    write(repo, "fixtures/runtime.txt", "initial")
    write(repo, "src/b.ts.gv-dependency.yaml", 'dependencies:\n  - inputs: ["//fixtures/runtime.txt"]\n    kind: content\n')
    base = commit(repo)
    with (repo / path).open("a") as stream:
        stream.write("\n# changed\n")
    result = plan_work(repo, lanes(), base, commit(repo))
    assert result.lanes == {"unit": False, "feature": True}, result.lane_reasons


@pytest.mark.parametrize("already_admitted", [True, False])
def test_full_contract_lane_does_not_disable_other_lanes_selection(repository, already_admitted):
    repo, _ = repository
    write(repo, "tests/contracts/repository.test.ts", TEST.format(
        imports="import { readFileSync } from 'node:fs'; readFileSync('README.md');"))
    config = lanes()
    config.lanes["contracts"] = Lane(roots=["tests/contracts"], inputs=["*" if already_admitted else "README.md"])
    base = commit(repo)
    write(repo, "src/b.ts", "import { a } from './a'; export const b = a + 2;")
    result = plan_work(repo, config, base, commit(repo))
    assert result.lanes == {"unit": not already_admitted, "feature": True, "contracts": True}, result.lane_reasons


def test_lane_admission_cannot_skip_file_selection_unknown_input_fallback(repository):
    repo, base = repository
    write(repo, "unknown-input.bin", "changed")
    head = commit(repo)
    selection = plan_affected_tests(SelectionRequest(cwd=repo, base=base))
    assert selection.mode == "full"
    result = plan_work(repo, lanes(), base, head)
    assert all(result.lanes.values()), result.lane_reasons

@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("report", {"unit": False, "feature": False}),
        ("test reads report", {"unit": True, "feature": False}),
        ("report and feature input", {"unit": False, "feature": True}),
        ("report and unknown file", {"unit": True, "feature": True}),
        ("was push triggered", {"unit": True, "feature": True}),
        ("previous unit failure", {"unit": True, "feature": False}),
        ("new push trigger", {"unit": True, "feature": True}),
        ("unreadable report", {"unit": True, "feature": True}),
    ],
)
def test_completed_workflow_report_edits_keep_bun_and_workflow_dependencies(repository, change, expected):
    repo, _ = repository
    path = ".github/workflows/report.yml"
    trigger = "on:\n  workflow_run:\n    workflows: [Validate]\n    types: [completed]\n  workflow_dispatch:\n"
    workflow = trigger + "jobs:\n  report:\n    runs-on: ubuntu-latest\n    steps: [{run: echo old}]\n"
    write(repo, path, workflow.replace(trigger, "on: push\n") if change == "was push triggered" else workflow)
    if change == "test reads report":
        write(repo, "tests/unit/a.test.ts", TEST.format(
            imports="import report from '../../.github/workflows/report.yml' with { type: 'text' };"
        ))
    base = commit(repo)
    updated = workflow.replace("echo old", "echo new")
    if change == "new push trigger":
        updated = updated.replace(trigger, "on: push\n")
    if change == "unreadable report":
        updated = "jobs: ["
    if change == "report and feature input":
        write(repo, "src/b.ts", "export const b = 3;\n")
    if change == "report and unknown file":
        write(repo, "fixtures/input.bin", "unmapped")
    write(repo, path, updated)
    failures = ["tests/unit/a.test.ts"] if change == "previous unit failure" else []
    head = commit(repo)
    # File selection drives both native execution and consumer preflight decisions.
    selection = plan_affected_tests(SelectionRequest(cwd=repo, base=base))
    if change in {"report", "previous unit failure"}:
        assert selection.mode == "none", selection.reason
    elif change in {"test reads report", "report and feature input"}:
        assert selection.mode == "scoped", selection.reason
        assert selection.selected_files == (
            ["tests/unit/a.test.ts"] if change == "test reads report" else ["tests/feature/b.test.ts"]
        )
    else:
        assert selection.mode == "full", selection.reason
    result = plan_work(repo, lanes(), base, head, previous_failures=failures)
    assert result.lanes == expected, result.lane_reasons


@pytest.mark.parametrize(
    ("edit", "mode"),
    [
        ("ci test", "none"),
        ("after gate", "none"),
        ("both", "none"),
        ("with source", "scoped"),
        ("with unknown", "full"),
        ("other python", "full"),
        ("deleted contract", "full"),
        ("preload reads ci", "full"),
        ("before gate", "full"),
        ("gate inputs", "full"),
        ("downstream job", "full"),
        ("worker", "full"),
        ("test reads ci", "scoped"),
        ("previous failure", "none"),
    ],
)
def test_bun_ci_only_changes_preserve_real_inputs(repository, edit, mode):
    repo, _ = repository
    path = ".github/workflows/check.yml"
    contract = ".github/tests/test_routing.py"
    workflow = """on: push
jobs:
  test:
    runs-on: ubuntu-latest
    steps: [{run: bun test}]
  gate:
    needs: test
    runs-on: ubuntu-latest
    steps:
      - uses: gigaverse-app/ci-esta/actions/validation-gate@v1
        with: {planner: plan}
      - run: echo old
"""
    if edit == "downstream job":
        workflow += "  ship:\n    needs: gate\n    runs-on: ubuntu-latest\n    steps: [{run: echo ship}]\n"
    if edit == "preload reads ci":
        write(repo, "bunfig.toml", '[test]\npreload = ["./setup.ts"]\n')
        write(repo, "setup.ts", "import config from './.github/tests/test_routing.py' with { type: 'text' };\n")
    if edit == "test reads ci":
        write(repo, "tests/feature/b.test.ts", TEST.format(
            imports="import config from '../../.github/tests/test_routing.py' with { type: 'text' };"
        ))
    write(repo, contract, "def test_passing(): pass\n")
    write(repo, path, workflow)
    base = commit(repo)
    if edit != "after gate":
        write(repo, contract, "def test_changed(): pass\n")
    if edit == "with source":
        write(repo, "src/b.ts", "export const b = 7;\n")
    if edit == "with unknown":
        write(repo, ".github/data.yml", "value: 1\n")
    if edit == "deleted contract":
        (repo / contract).unlink()
    if edit == "other python":
        write(repo, ".github/tests/setup.py", "pass\n")
    if edit in {"after gate", "both", "downstream job", "previous failure"}:
        write(repo, path, workflow.replace("echo old", "echo new"))
    if edit == "worker":
        write(repo, path, workflow.replace("bun test", "bun test --isolate"))
    if edit == "gate inputs":
        write(repo, path, workflow.replace("planner: plan", "planner: other"))
    if edit == "before gate":
        write(repo, path, workflow.replace("      - uses:", "      - run: echo first\n      - uses:"))
    head = commit(repo)
    selection = plan_affected_tests(SelectionRequest(cwd=repo, base=base))
    result = plan_work(repo, lanes(), base, head, previous_failures=(
        ["tests/unit/a.test.ts"] if edit == "previous failure" else []
    ))
    assert selection.mode == mode, selection.reason
    if mode == "scoped":
        assert selection.selected_files == ["tests/feature/b.test.ts"]
    assert result.lanes == {
        "unit": mode == "full" or edit == "previous failure",
        "feature": mode != "none",
    }, result.lane_reasons
