"""Real Git repository tests for unified diff reading, worktree validation, and non-ASCII paths."""

from __future__ import annotations

from pathlib import Path

import pytest

from ci_esta.git import Change, committed_changes, git, require_committed_tree
from ci_esta.testing.baseline_policy import fetched_delta
from ci_esta.testing.collect_changes import _serialize_paths, read_paths


def _init_repo(root: Path) -> None:
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "CI test")
    git(root, "config", "user.email", "ci@example.test")
    # Explicitly enable quotePath so any non-`-z` diff mangles non-ASCII filenames into octal escapes.
    git(root, "config", "core.quotePath", "true")
    git(root, "remote", "add", "origin", str(root))


def test_committed_changes_preserves_statuses_spaces_and_non_ascii_paths(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/keep.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "tests/remove.py").write_text("y = 1\n", encoding="utf-8")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "base")
    base = git(tmp_path, "rev-parse", "HEAD").strip()

    assert committed_changes(tmp_path, base, base) == []

    (tmp_path / "tests/keep.py").write_text("x = 2\n", encoding="utf-8")
    (tmp_path / "tests/remove.py").unlink()
    (tmp_path / "tests/test_caf\u00e9.py").write_text("def test_ok(): pass\n", encoding="utf-8")
    (tmp_path / "tests/with space.py").write_text("def test_space(): pass\n", encoding="utf-8")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "changes")
    head = git(tmp_path, "rev-parse", "HEAD").strip()

    changes = committed_changes(tmp_path, base, head)
    assert changes == [
        Change(status="M", path="tests/keep.py"),
        Change(status="D", path="tests/remove.py"),
        Change(status="A", path="tests/test_caf\u00e9.py"),
        Change(status="A", path="tests/with space.py"),
    ]


def test_require_committed_tree_allows_clean_and_ignored_files_and_rejects_dirty_or_untracked(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    (tmp_path / ".gitignore").write_text("ignored.tmp\n", encoding="utf-8")
    (tmp_path / "tracked.py").write_text("a = 1\n", encoding="utf-8")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "clean")

    (tmp_path / "ignored.tmp").write_text("cache\n", encoding="utf-8")
    require_committed_tree(tmp_path)

    (tmp_path / "untracked.py").write_text("u = 1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Untracked inputs"):
        require_committed_tree(tmp_path)
    (tmp_path / "untracked.py").unlink()

    (tmp_path / "tracked.py").write_text("a = 2\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Tracked worktree differs"):
        require_committed_tree(tmp_path)


def test_fetched_delta_preserves_non_ascii_filenames_without_octal_quoting(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_base.py").write_text("def test_base(): pass\n", encoding="utf-8")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "base")
    base = git(tmp_path, "rev-parse", "HEAD").strip()

    non_ascii = "tests/test_caf\u00e9.py"
    (tmp_path / non_ascii).write_text("def test_cafe(): pass\n", encoding="utf-8")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "add non-ascii test")
    head = git(tmp_path, "rev-parse", "HEAD").strip()

    # Confirm raw git diff without -z would indeed mangle this path under core.quotePath=true.
    raw_quoted = git(tmp_path, "diff", "--no-renames", "--name-only", base, head).strip()
    assert raw_quoted != non_ascii

    assert fetched_delta(tmp_path, base, head) == (non_ascii,)
    assert fetched_delta(tmp_path, "d" * 40, head) is None


def test_committed_changes_and_require_committed_tree_ignore_relative_and_submodule_config(tmp_path: Path) -> None:
    sub = tmp_path / "sub_origin"
    sub.mkdir()
    _init_repo(sub)
    (sub / "s.txt").write_text("v1\n", encoding="utf-8")
    git(sub, "add", ".")
    git(sub, "commit", "-qm", "sub v1")

    repo = tmp_path / "repo"
    repo.mkdir()
    _init_repo(repo)
    (repo / "pkg").mkdir()
    (repo / "pkg/a.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "root.py").write_text("r = 1\n", encoding="utf-8")
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "vendor/sub")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "base")
    base = git(repo, "rev-parse", "HEAD").strip()

    # Enable git settings that previously hid changes outside subdirs or in submodules.
    git(repo, "config", "diff.relative", "true")
    git(repo, "config", "diff.ignoreSubmodules", "all")

    (sub / "s.txt").write_text("v2\n", encoding="utf-8")
    git(sub, "add", ".")
    git(sub, "commit", "-qm", "sub v2")
    git(repo / "vendor/sub", "pull", "-q", "origin", "main")
    (repo / "root.py").write_text("r = 2\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "bump root and submodule")
    head = git(repo, "rev-parse", "HEAD").strip()

    # Called from a subdirectory, committed_changes still sees root.py and vendor/sub.
    changes = committed_changes(repo / "pkg", base, head)
    assert changes == [Change(status="M", path="root.py"), Change(status="M", path="vendor/sub")]

    # Called from a subdirectory, require_committed_tree still rejects untracked files at repo root.
    (repo / "untracked_at_root.py").write_text("u = 1\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Untracked inputs"):
        require_committed_tree(repo / "pkg")
    (repo / "untracked_at_root.py").unlink()
    require_committed_tree(repo / "pkg")


def test_raw_git_paths_and_collector_reject_embedded_line_separators(tmp_path: Path) -> None:
    _init_repo(tmp_path)
    (tmp_path / "base.txt").write_text("b\n", encoding="utf-8")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "base")
    base = git(tmp_path, "rev-parse", "HEAD").strip()

    cr_path = "docs/with\rcr.md"
    (tmp_path / "docs").mkdir()
    (tmp_path / cr_path).write_text("ok\n", encoding="utf-8")
    git(tmp_path, "add", "-A")
    git(tmp_path, "commit", "-qm", "add cr filename")
    head = git(tmp_path, "rev-parse", "HEAD").strip()

    # Raw NUL-delimited Git reading preserves literal CR without rewriting it into LF.
    assert fetched_delta(tmp_path, base, head) == (cr_path,)
    # Line-delimited collector serialization refuses non-round-trippable paths (falls back conservatively).
    assert _serialize_paths((cr_path,)) is None
    assert _serialize_paths(("docs/one.md\nREADME.md",)) is None
    assert _serialize_paths(("docs/u\u2028sep.md",)) is None
    round_trip = tmp_path / "changed.txt"
    serialized = _serialize_paths(("tests/test_caf\u00e9.py", "tests/with space.py"))
    assert serialized is not None
    round_trip.write_text(serialized, encoding="utf-8")
    assert read_paths(str(round_trip)) == ("tests/test_caf\u00e9.py", "tests/with space.py")
