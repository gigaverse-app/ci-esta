"""Keep reports about local test runs on a branch of their own, without touching the checkout."""

from __future__ import annotations

import re
import subprocess
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from ci_esta.git import git

BRANCH = "local-test-reports"
_REF = f"refs/heads/{BRANCH}"
# Below `reports/`: earlier versions write to no branch that holds anything else at its top.
CLAIMS = "reports/claims/"
_ATTEMPTS = 10
_MAX_BYTES = 4 * 1024 * 1024
_PATH = re.compile(r"reports/(?:claims/)?(?:[0-9a-f]{40}|[0-9a-f]{64})/\d{8}T\d{6}Z-([0-9a-f]{12})\.json")
_README = f"""\
# Local test reports

`ci-esta local-tests run` wrote this branch. Each file is a report about one test run on somebody's machine:
`reports/<commit>/<time>-<id>.json`. Never merge this branch. It shares no history with the code.
`reports/claims/<tree>/<time>-<id>.json` is what the author of a change said before a run: which tests it can affect.

These reports are information for people, not proof: whoever can push can write a file here.
CI does not read them, and no check is skipped because of them.

Look at the reports for the commit that you have checked out:

```sh
git fetch origin {BRANCH}
git grep -h . FETCH_HEAD -- ":/reports/$(git rev-parse HEAD)"        # reports for this commit
git grep -l "$(git rev-parse 'HEAD^{{tree}}')" FETCH_HEAD -- :/reports  # also for another commit with the same files
```
"""


@dataclass(frozen=True)
class StoredFile:
    """A file found on the branch. `content` is empty when it is not a file that `store` would write."""

    path: str
    content: str
    on_remote: bool


def resolve(repo: Path, name: str) -> str | None:
    return _answer(repo, "rev-parse", "--verify", "--quiet", name)


def _answer(repo: Path, *args: str) -> str | None:
    """Git's answer, or `None` for exit code 1, with which these commands say "there is none"."""
    try:
        return git(repo, *args).strip()
    except subprocess.CalledProcessError as error:
        if error.returncode == 1:
            return None
        raise


def choose_remote(repo: Path, wanted: str | None) -> str | None:
    names = git(repo, "remote").splitlines()
    if wanted is not None and wanted not in names:
        raise ValueError(f"no remote is named {wanted}")
    if wanted or not names:
        return wanted
    if "origin" in names:
        return "origin"
    if len(names) > 1:
        raise ValueError(f"several remotes and none is named origin; choose one with --remote: {', '.join(names)}")
    return names[0]


def require_usable(repo: Path) -> None:
    """Find out before the tests, not after them, that a report could not be stored."""
    _local_tip(repo)
    # No branch points to this commit. It finds a missing name or signing key and asks for a passphrase.
    _commit_tree(repo, _write_object(repo, "tree", ""), [], "trial")


def _local_tip(repo: Path) -> str | None:
    if f"branch {_REF}" in git(repo, "worktree", "list", "--porcelain").splitlines():
        raise ValueError(f"the branch {BRANCH} is checked out; switch that worktree to another branch")
    tip = resolve(repo, f"{_REF}^{{commit}}")
    _require_own(repo, tip, BRANCH)
    return tip


def _require_own(repo: Path, tip: str | None, name: str) -> None:
    held = git(repo, "ls-tree", "-z", "--name-only", tip).split("\0") if tip else []
    if set(held) - {"README.md", "reports", ""}:
        raise ValueError(f"the branch {name} holds other files than reports, so nothing is written to it")


def store(repo: Path, folder: str, stem: str, content: str, message: str) -> str:
    """Commit one file to the local branch and return its path there."""
    blob = _write_object(repo, "blob", content)
    path = f"reports/{folder}/{stem}-{blob[:12]}.json"
    for _ in range(_ATTEMPTS):
        old = _local_tip(repo)
        files = [(blob, path)] if old else [(blob, path), (_write_object(repo, "blob", _README), "README.md")]
        new = _commit(repo, old, files, [old] if old else [], message)
        try:
            _move_branch(repo, new, old)
            return path
        except subprocess.CalledProcessError:
            if resolve(repo, _REF) == old:
                raise
    raise ValueError(f"other processes kept changing the branch {BRANCH}")


def _move_branch(repo: Path, new: str, old: str | None) -> None:
    git(repo, "update-ref", _REF, new, old or "0" * len(new))


def _write_object(repo: Path, kind: str, content: str) -> str:
    with TemporaryDirectory() as folder:
        file = Path(folder) / "object"
        file.write_bytes(content.encode("utf-8"))
        return git(repo, "hash-object", "-t", kind, "-w", "--no-filters", str(file)).strip()


def _commit(repo: Path, base: str | None, files: list[tuple[str, str]], parents: list[str], message: str) -> str:
    """Commit the tree of `base` with `files` (blob, path) added, through an index of its own."""
    with TemporaryDirectory() as folder:
        env = {"GIT_INDEX_FILE": str(Path(folder) / "index")}
        # A split index would leave a shared part in the repository.
        own = ("-c", "core.splitIndex=false")
        if base:
            git(repo, *own, "read-tree", base, env=env)
        for blob, path in files:
            git(repo, *own, "update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", env=env)
        tree = git(repo, *own, "write-tree", env=env).strip()
    return _commit_tree(repo, tree, parents, message)


def _commit_tree(repo: Path, tree: str, parents: list[str], message: str) -> str:
    # `commit-tree` does not read the setting: without -S it makes an unsigned commit and says nothing.
    signed = git(repo, "config", "--type=bool", "--default=false", "--get", "commit.gpgSign").strip() == "true"
    options = [*(["-S"] if signed else []), *(arg for parent in parents for arg in ("-p", parent))]
    # Where no name is set, Git would make one up from the names of the user and the machine.
    return git(repo, "-c", "user.useConfigOnly=true", "commit-tree", *options, "-m", message, tree).strip()


def _tracking(remote: str) -> str:
    return f"refs/remotes/{remote}/{BRANCH}"


def _remote_tip(repo: Path, remote: str) -> str | None:
    """Fetch the remote's branch; `None` says that it has none. A remote that does not answer raises."""
    listed = [line.split("\t") for line in git(repo, "ls-remote", remote, _REF).splitlines()]
    tip = next((tip for tip, name in listed if name == _REF), None)
    if tip is None:
        return None
    try:
        git(repo, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--no-write-fetch-head", remote,
            f"+{_REF}:{_tracking(remote)}")
    except subprocess.CalledProcessError:
        # Another process that fetches in this clone holds the tracking ref. The commit is what counts.
        if resolve(repo, f"{tip}^{{commit}}") is None:
            raise
    return tip


def _added_reports(repo: Path, base: str, tip: str) -> list[tuple[str, str]]:
    """Reports (blob, path) that `tip` has and `base` has not."""
    raw = git(repo, "diff-tree", "-r", "-z", "--raw", "--no-renames", "--diff-filter=A", base, tip, "--", "reports")
    fields = raw.split("\0")[:-1]
    return [(entry.split()[3], path) for entry, path in zip(fields[::2], fields[1::2], strict=True)]


def push(repo: Path, remote: str) -> list[str]:
    """Send this clone's files, joined with those of others, and return the paths that the remote did not have."""
    for _ in range(_ATTEMPTS):
        theirs = _remote_tip(repo, remote)
        ours = _local_tip(repo)
        if ours is None:
            return []
        _require_own(repo, theirs, f"{BRANCH} of {remote}")
        base = _answer(repo, "merge-base", ours, theirs) if theirs else None
        added = _added_reports(repo, base or _write_object(repo, "tree", ""), ours)
        if not added:
            return []
        if theirs is None or base == theirs:
            new = ours
        else:  # Only what this clone added goes on top of theirs, so what they removed stays removed.
            new = _commit(repo, theirs, added, [theirs, ours], "merge reports")
        try:
            git(repo, "push", "--quiet", remote, f"{new}:{_REF}")
        except subprocess.CalledProcessError:
            if _remote_tip(repo, remote) == theirs:
                raise  # Nobody else was quicker: the push itself was refused.
            continue
        if new != ours:
            with suppress(subprocess.CalledProcessError):  # Another process stored a report; the next push joins them.
                _move_branch(repo, new, ours)
        return [path for _, path in added]
    raise ValueError(f"the branch {BRANCH} of {remote} kept moving")


def read(repo: Path, tree: str, remote: str | None, *, reports: bool = True) -> tuple[list[StoredFile], bool]:
    """Reports that name `tree` and claims for it, from the remote and this clone, and whether the remote could be read.

    Without a remote: all that this clone holds, so also what it fetched earlier.
    Without `reports`: only the claims. Then it also fails where a partial clone would fetch what it lacks.
    """
    env = {} if reports else {"GIT_ALLOW_PROTOCOL": "none"}
    reached, theirs = True, None
    if remote:
        try:
            theirs = _remote_tip(repo, remote)
        except subprocess.CalledProcessError:
            reached, theirs = False, resolve(repo, _tracking(remote))
    found: dict[str, StoredFile] = {}
    tips = [(theirs, True), (resolve(repo, _REF), False)]
    if remote is None:  # `**`, because the name of a remote can hold a slash.
        fetched = git(repo, "for-each-ref", "--format=%(objectname)", f"refs/remotes/**/{BRANCH}")
        tips += [(tip, False) for tip in fetched.splitlines()]
    for tip, on_remote in tips:
        if tip is None:
            continue
        names = git(repo, "ls-tree", "-r", "-z", "--name-only", tip, "--", f"{CLAIMS}{tree}/", env=env)
        if reports:
            names += _answer(repo, "grep", "--no-color", "-l", "-z", "-F", "-e", tree, tip, "--", ":(top)reports",
                             f":(top,exclude){CLAIMS}") or ""
        for name in filter(None, names.split("\0")):
            path = name.removeprefix(f"{tip}:")
            entry = git(repo, "ls-tree", "-l", "-z", tip, "--", path, env=env)
            if entry not in found:  # The same file is often on the remote and in this clone.
                found[entry] = StoredFile(path, _content(repo, path, entry), on_remote)
    return list(found.values()), reached


def _content(repo: Path, path: str, entry: str) -> str:
    form = _PATH.fullmatch(path)
    if form is None:
        return ""
    mode, _, blob, size = entry.partition("\t")[0].split()
    if mode != "100644" or not blob.startswith(form[1]) or int(size) > _MAX_BYTES:
        return ""
    return git(repo, "cat-file", "blob", blob)
