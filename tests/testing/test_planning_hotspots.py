"""Unit tests for batched Git reads, CSafeLoader YAML loading, WorkflowGraph reuse, and declaration memoization."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
import yaml
from selective_deps import DependencyDeclarationError

from ci_esta import git as git_mod
from ci_esta.testing import dependencies as deps_mod
from ci_esta.workflow_graph import WorkflowGraph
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
