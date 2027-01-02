"""Unit tests for batched Git reads, CSafeLoader YAML loading, WorkflowGraph reuse, and declaration memoization."""

from __future__ import annotations

import ast
import subprocess
from pathlib import Path

import pytest
import yaml
from selective_deps import DependencyDeclarationError

from ci_esta import git as git_mod
from ci_esta import yaml_io as yaml_io_mod
from ci_esta.testing import dependencies as deps_mod
from ci_esta.testing.lane_inference import cargo_command_manifests
from ci_esta.workflow_graph import PackageKind, WorkflowGraph
from ci_esta.yaml_io import safe_load_yaml
from tests.testing.git_repo import commit, write


def _init_repo(repo: Path) -> None:
    subprocess.run(["git", "init", "-q", str(repo)], check=True)


def test_read_files_at_revision_handles_spaces_unicode_missing_binary_empty_and_trees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    (repo / "dir with spaces").mkdir(parents=True)
    (repo / "dir with spaces/file name.txt").write_bytes(b"line1\r\nline2\rline3\n")
    (repo / "dir with spaces/trailing space ").write_bytes(b"trailing\n")
    (repo / "unicode_שלום.txt").write_text("שלום עולם\n", encoding="utf-8")
    (repo / "empty.txt").write_bytes(b"")
    (repo / "binary.bin").write_bytes(b"\x00\xff\xfe\r\nbin")
    rev = commit(repo)

    calls: list[list[str]] = []
    real_run = subprocess.run

    def spy_run(cmd, *args, **kwargs):
        calls.append(list(cmd))
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(git_mod.subprocess, "run", spy_run)

    # Empty input spawns zero Git subprocesses.
    assert git_mod.read_files_at_revision(repo, rev, []) == {}
    assert calls == []

    paths = [
        "dir with spaces/file name.txt",
        "dir with spaces/trailing space ",
        "unicode_שלום.txt",
        "empty.txt",
        "binary.bin",
        "missing.txt",
        "foo blob 5",
        "dir with spaces",  # tree object, must be drained and mapped to None without corrupting later blobs
        "unicode_שלום.txt",  # duplicate path
    ]
    batch = git_mod.read_files_at_revision(repo, rev, paths)

    # Every non-newline path is served by ONE `git cat-file --batch` subprocess.
    assert len(calls) == 1
    assert calls[0][-2:] == ["cat-file", "--batch"]

    assert batch["dir with spaces/file name.txt"] == "line1\nline2\nline3\n"
    assert batch["dir with spaces/trailing space "] == "trailing\n"
    assert batch["unicode_שלום.txt"] == "שלום עולם\n"
    assert batch["empty.txt"] == ""
    assert batch["binary.bin"] == git_mod.git(repo, "show", f"{rev}:binary.bin")
    assert batch["missing.txt"] is None
    assert batch["foo blob 5"] is None
    assert batch["dir with spaces"] is None


def test_read_files_at_revision_missing_revision_and_non_git_directory(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    write(repo, "a.txt", "ok\n")
    commit(repo)

    missing_rev = "deadbeef" * 5
    assert git_mod.read_files_at_revision(repo, missing_rev, ["a.txt"]) == {"a.txt": None}

    non_repo = tmp_path / "not-a-repo"
    non_repo.mkdir()
    with pytest.raises(subprocess.CalledProcessError):
        git_mod.read_files_at_revision(non_repo, "HEAD", ["a.txt"])


def test_safe_load_yaml_matches_yaml_1_1_and_handles_bytes_and_surrogates() -> None:
    samples: list[str | bytes] = [
        "",
        b"",
        "on:\n  push:\n    branches: [main]\n",
        b"flag: yes\nbase60: 10:20\n",
        "jobs:\n  test:\n    runs-on: ubuntu-latest\n",
    ]
    for sample in samples:
        assert safe_load_yaml(sample) == yaml.safe_load(sample)

    # Surrogate-escaped bytes from non-UTF-8 files must raise yaml.YAMLError (never UnicodeEncodeError).
    with pytest.raises(yaml.YAMLError):
        safe_load_yaml("a: \udcff\n")


def test_workflow_graph_for_revision_caches_immutable_trees_and_invalidates_on_new_commits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    WorkflowGraph.clear_revision_cache()
    repo = tmp_path / "repo"
    _init_repo(repo)
    workflow = (
        "on: pull_request\n"
        "jobs:\n"
        "  plan:\n"
        "    outputs:\n"
        "      lanes: ${{ steps.plan.outputs.lanes }}\n"
        "    steps:\n"
        "      - run: echo ok\n"
        "  tests:\n"
        "    needs: plan\n"
        "    if: ${{ fromJSON(needs.plan.outputs.lanes).tests }}\n"
        "    steps:\n"
        "      - run: python scripts/check.py\n"
    )
    write(repo, ".github/workflows/ci.yml", workflow)
    write(repo, "scripts/check.py", "print('v1')\n")
    first = commit(repo)

    g1 = WorkflowGraph.for_revision(repo, "HEAD")
    g2 = WorkflowGraph.for_revision(repo, first)
    assert g1 is g2

    # Checkout mode (revision=None) is never cached because the working tree is mutable.
    w1 = WorkflowGraph.for_revision(repo, None)
    w2 = WorkflowGraph.for_revision(repo, None)
    assert w1 is not w2

    # A new commit changes HEAD's tree OID, invalidating the cache entry automatically.
    write(repo, "scripts/check.py", "print('v2')\n")
    second = commit(repo)
    assert second != first
    g3 = WorkflowGraph.for_revision(repo, "HEAD")
    assert g3 is not g1
    assert g3.text("scripts/check.py") == "print('v2')\n"

    # Building a fresh WorkflowGraph at a revision batches reads via cat-file rather than per-file git show.
    show_calls: list[list[str]] = []
    real_run = subprocess.run

    def spy_run(cmd, *args, **kwargs):
        if len(cmd) >= 4 and cmd[3] == "show":
            show_calls.append(list(cmd))
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(git_mod.subprocess, "run", spy_run)
    fresh = WorkflowGraph(repo, second)
    assert fresh.text("scripts/check.py") == "print('v2')\n"
    assert show_calls == []


def test_declared_edges_memoizes_by_content_and_invalidates_on_manifest_or_inventory_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    deps_mod.clear_declared_edges_cache()
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "src").mkdir()
    (repo / "src/a.txt").write_text("a\n", encoding="utf-8")
    (repo / "src/b.txt").write_text("b\n", encoding="utf-8")
    (repo / "src/reader.py").write_text("pass\n", encoding="utf-8")
    manifest = repo / "src/.gv-dependencies.yaml"
    manifest.write_text("dependencies:\n  - readers: [reader.py]\n    inputs: [a.txt]\n", encoding="utf-8")

    files = {"src/a.txt", "src/b.txt", "src/reader.py", "src/.gv-dependencies.yaml"}
    call_count = 0
    real_edges = deps_mod.dependency_edges

    def spy_edges(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        return real_edges(*args, **kwargs)

    monkeypatch.setattr(deps_mod, "dependency_edges", spy_edges)

    first = deps_mod.declared_edges(repo, files)
    assert first["src/reader.py"] == {"src/a.txt", "src/.gv-dependencies.yaml"}
    assert call_count == 1

    # Mutating the returned dict/set must not affect subsequent cached reads.
    first["src/reader.py"].add("mutated")
    second = deps_mod.declared_edges(repo, files)
    assert second["src/reader.py"] == {"src/a.txt", "src/.gv-dependencies.yaml"}
    assert call_count == 1

    # Editing manifest content invalidates the cache immediately.
    manifest.write_text("dependencies:\n  - readers: [reader.py]\n    inputs: [b.txt]\n", encoding="utf-8")
    third = deps_mod.declared_edges(repo, files)
    assert third["src/reader.py"] == {"src/b.txt", "src/.gv-dependencies.yaml"}
    assert call_count == 2

    # Changing the tracked file inventory invalidates the cache even with identical manifest bytes.
    (repo / "src/c.txt").write_text("c\n", encoding="utf-8")
    fourth = deps_mod.declared_edges(repo, files | {"src/c.txt"})
    assert fourth["src/reader.py"] == {"src/b.txt", "src/.gv-dependencies.yaml"}
    assert call_count == 3

    # Errors are never cached and keep the caller's revision label.
    manifest.write_text("dependencies:\n  - readers: [reader.py]\n    inputs: [missing.txt]\n", encoding="utf-8")
    with pytest.raises(DependencyDeclarationError, match=r"missing\.txt"):
        deps_mod.declared_edges(repo, files)
    with pytest.raises(DependencyDeclarationError, match=r"missing\.txt"):
        deps_mod.declared_edges(repo, files)
    assert call_count == 5

    # Empty manifest set short-circuits without calling selective_deps.
    assert deps_mod.declared_edges(repo, {"src/a.txt", "src/reader.py"}) == {}
    assert call_count == 5


def test_read_files_at_revision_newline_fallback_returns_only_blobs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_repo(repo)
    write(repo, "seed.txt", "seed\n")
    seed_commit = commit(repo)

    blob_oid = git_mod.git(repo, "hash-object", "-w", "--stdin", stdin="blob body\r\n").strip()
    inner_oid = git_mod.git(repo, "hash-object", "-w", "--stdin", stdin="inside\n").strip()
    git_mod.git(repo, "update-index", "--add", "--cacheinfo", f"100644,{blob_oid},nl\nfile.txt")
    git_mod.git(repo, "update-index", "--add", "--cacheinfo", f"100644,{inner_oid},nl\ndir/inner.txt")
    git_mod.git(repo, "update-index", "--add", "--cacheinfo", f"160000,{seed_commit},nl\nsubmod")
    tree_oid = git_mod.git(repo, "write-tree").strip()

    result = git_mod.read_files_at_revision(
        repo,
        tree_oid,
        ["nl\nfile.txt", "nl\ndir", "nl\nsubmod", "nl\nmissing.txt"],
    )
    assert result == {
        "nl\nfile.txt": "blob body\n",
        "nl\ndir": None,
        "nl\nsubmod": None,
        "nl\nmissing.txt": None,
    }


def test_safe_load_yaml_falls_back_to_safe_loader_on_csafeloader_syntax_differences(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shorthand = "on: {pull_request:, push:}\njobs:\n  test:\n    runs-on: ubuntu-latest\n"
    expected = yaml.safe_load(shorthand)
    assert expected == {True: {"pull_request": None, "push": None}, "jobs": {"test": {"runs-on": "ubuntu-latest"}}}

    # Default path (CSafeLoader on libyaml builds, retrying SafeLoader on YAMLError).
    assert safe_load_yaml(shorthand) == expected

    # Pure-Python SafeLoader path directly (e.g. environments without libyaml).
    monkeypatch.setattr(yaml_io_mod, "_SAFE_LOADER", yaml.SafeLoader)
    assert safe_load_yaml(shorthand) == expected

    # Truly invalid YAML still raises yaml.YAMLError.
    with pytest.raises(yaml.YAMLError):
        safe_load_yaml(":\n  - [\n")


def test_workflow_graph_for_revision_pins_lazy_reads_to_immutable_tree_after_head_moves(tmp_path: Path) -> None:
    WorkflowGraph.clear_revision_cache()
    repo = tmp_path / "repo"
    _init_repo(repo)
    workflow = (
        "on: pull_request\n"
        "jobs:\n"
        "  plan:\n"
        "    outputs:\n"
        "      lanes: ${{ steps.plan.outputs.lanes }}\n"
        "    steps:\n"
        "      - run: echo ok\n"
        "  rust:\n"
        "    needs: plan\n"
        "    if: ${{ fromJSON(needs.plan.outputs.lanes).rust }}\n"
        "    steps:\n"
        "      - working-directory: crates/one\n"
        "        run: cargo test\n"
    )
    write(repo, ".github/workflows/ci.yml", workflow)
    write(repo, "Cargo.toml", '[workspace]\nmembers = ["crates/one"]\n')
    write(repo, "crates/one/Cargo.toml", '[package]\nname = "one"\nversion = "0.1.0"\n')
    commit_a = commit(repo)

    # Cache via symbolic HEAD at commit A before Cargo.toml has been lazily read.
    cached_head = WorkflowGraph.for_revision(repo, "HEAD")

    # Move HEAD to commit B where crates/one is excluded from the root workspace.
    write(repo, "Cargo.toml", '[workspace]\nmembers = []\nexclude = ["crates/one"]\n')
    commit(repo)

    # Request commit A by SHA (cache hit) and trigger lazy Cargo.toml reads.
    hit_a = WorkflowGraph.for_revision(repo, commit_a)
    assert hit_a is cached_head
    fresh_a = WorkflowGraph(repo, commit_a)
    assert cargo_command_manifests(hit_a) == cargo_command_manifests(fresh_a) == {"rust": {"Cargo.toml"}}


def test_workflow_graph_script_package_prefilter_skips_ast_parse_and_preserves_semantics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    WorkflowGraph.clear_revision_cache()
    repo = tmp_path / "repo"
    _init_repo(repo)
    workflow = (
        "on: pull_request\n"
        "jobs:\n"
        "  plan:\n"
        "    outputs:\n"
        "      lanes: ${{ steps.plan.outputs.lanes }}\n"
        "    steps:\n"
        "      - run: echo ok\n"
        "  plain:\n"
        "    needs: plan\n"
        "    if: ${{ fromJSON(needs.plan.outputs.lanes).plain }}\n"
        "    steps:\n"
        "      - run: python scripts/plain.py\n"
        "  doc_only:\n"
        "    needs: plan\n"
        "    if: ${{ fromJSON(needs.plan.outputs.lanes).doc_only }}\n"
        "    steps:\n"
        "      - run: python scripts/doc_only.py\n"
        "  builder:\n"
        "    needs: plan\n"
        "    if: ${{ fromJSON(needs.plan.outputs.lanes).builder }}\n"
        "    steps:\n"
        "      - run: python scripts/build_pkg.py\n"
        "  node_pack:\n"
        "    needs: plan\n"
        "    if: ${{ fromJSON(needs.plan.outputs.lanes).node_pack }}\n"
        "    steps:\n"
        "      - run: bash scripts/pack.sh\n"
    )
    write(repo, ".github/workflows/ci.yml", workflow)
    write(repo, "scripts/plain.py", 'print("hello world")\n')
    write(repo, "scripts/doc_only.py", '"""Document uv build without running it."""\n# npm pack\nprint("ok")\n')
    write(repo, "scripts/build_pkg.py", 'import os\nos.system("uv build")\n')
    write(repo, "scripts/pack.sh", "#!/usr/bin/env bash\nnpm\\\npack\n")
    write(repo, "package.json", '{"name": "demo"}\n')
    rev = commit(repo)

    parsed_sources: list[str] = []
    real_parse = ast.parse

    def spy_parse(source, *args, **kwargs):
        parsed_sources.append(source)
        return real_parse(source, *args, **kwargs)

    monkeypatch.setattr(ast, "parse", spy_parse)

    graph = WorkflowGraph(repo, rev)
    # plain.py has no packaging command anywhere, so ast.parse is never invoked for it.
    assert not any("hello world" in src for src in parsed_sources)
    assert len(parsed_sources) == 2

    assert graph.jobs[(".github/workflows/ci.yml", "plain")].package_kinds == set()
    assert graph.jobs[(".github/workflows/ci.yml", "doc_only")].package_kinds == set()
    assert graph.jobs[(".github/workflows/ci.yml", "builder")].package_kinds == {PackageKind.PYTHON}
    assert graph.jobs[(".github/workflows/ci.yml", "node_pack")].node_package_dirs == {""}
