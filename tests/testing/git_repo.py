"""Real Git repositories for tests of tools that read committed trees."""

import subprocess
from collections.abc import Callable
from pathlib import Path


def git(root: Path, *args: str) -> str:
    """Run a Git command in `root` with isolated test author identity and no hooks."""
    return subprocess.check_output(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "-c",
            "core.hooksPath=",
            *args,
        ],
        text=True,
    ).strip()


def write(root: Path, path: str, content: str = "") -> None:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def commit(root: Path, message: str = "fixture") -> str:
    """Commit the whole working tree, ignoring the developer's identity and hooks, and return HEAD."""
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "-c",
            "core.hooksPath=",
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            message,
        ],
        check=True,
        capture_output=True,
    )
    return subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()


def merge_pr(
    root: Path,
    *,
    base: str,
    mutate: Callable[[], None],
    base_branch: str = "main",
    head_branch: str = "release-please--branches--main",
    message: str = "chore(main): release",
) -> tuple[str, str]:
    """Commit `mutate()` on `head_branch` from `base` and merge it into `base_branch` with `--no-ff`."""
    git(root, "checkout", "-q", "-b", head_branch, base)
    mutate()
    pr_head = commit(root, message)
    git(root, "checkout", "-q", base_branch)
    git(root, "merge", "--no-ff", "--no-edit", "-q", pr_head)
    merge_sha = git(root, "rev-parse", "HEAD")
    return pr_head, merge_sha
