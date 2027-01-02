"""Real Git repository tests for unified diff reading, worktree validation, and non-ASCII paths."""

from __future__ import annotations

from pathlib import Path

import pytest

from ci_esta.git import Change, committed_changes, git, require_committed_tree
from ci_esta.testing.baseline_policy import fetched_delta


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
