"""What a local checkout proves about the files a run worked on. It is never fetched into."""

from __future__ import annotations

import re
import subprocess
from bisect import bisect_right
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from operator import attrgetter
from pathlib import Path, PurePosixPath
from typing import Protocol

from ci_esta.ci_observability.models import RunWithoutAttemptV1
from ci_esta.git import git

OBJECT_ID = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
TREE_PAIR = re.compile(r"([0-9a-f]{40,64}) ([0-9a-f]{40,64})\n")
#: Programs read such files, whatever their suffix.
PROGRAM_FOLDERS = frozenset({"test", "tests", "testdata", "fixtures", "__fixtures__", "__snapshots__", "prompts",
                             "templates"})
DOCUMENTATION_SUFFIXES = frozenset({".md", ".mdx", ".markdown", ".rst", ".adoc", ".asciidoc"})
DOCUMENTATION_FOLDERS = frozenset({"doc", "docs", "documentation"})
PICTURE_SUFFIXES = frozenset({".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".drawio"})
DOCUMENTATION_NAMES = frozenset({"license", "license.txt", "licence", "notice", "authors", "copying", "changelog"})


@dataclass(frozen=True, slots=True)
class Commit:
    committed_at: datetime
    tree: str
    parents: tuple[str, ...]


class CodeReader(Protocol):
    """A checkout, asked in batches. A commit it does not have is absent from the answer."""

    root: Path

    def default_branch(self) -> str | None: ...

    def tip(self, branch: str) -> str | None: ...

    def is_shallow(self) -> bool: ...

    def commits(self, shas: Collection[str]) -> dict[str, Commit]:
        """These commits and all their ancestors, children before parents."""
        ...

    def changed_paths(self, trees: Collection[tuple[str, str]]) -> dict[tuple[str, str], list[str]]:
        """The paths that differ between two trees. A pair that cannot be read is absent."""
        ...


class GitReader:
    def __init__(self, root: Path) -> None:
        self.root = root
        if self._ask("rev-parse", "--git-dir") is None:
            raise ValueError(f"{root} is not a readable Git checkout")

    def default_branch(self) -> str | None:
        name = self._ask("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
        return name.removeprefix("origin/") if name else None

    def tip(self, branch: str) -> str | None:
        found = (self._ask("rev-parse", "--verify", "--quiet", "--end-of-options", f"{ref}/{branch}^{{commit}}")
                 for ref in ("refs/remotes/origin", "refs/heads"))
        return next(filter(None, found), None)

    def is_shallow(self) -> bool:
        return self._ask("rev-parse", "--is-shallow-repository") == "true"

    def commits(self, shas: Collection[str]) -> dict[str, Commit]:
        # rev-list also takes options such as --all from standard input, so only plain object IDs may reach it.
        wanted = sorted({sha for sha in shas if OBJECT_ID.fullmatch(sha)})
        if not wanted:
            return {}
        output = git(self.root, "rev-list", "--topo-order", "--ignore-missing", "--stdin",
                     "--format=tformat:%H %ct %T %P", stdin="\n".join(wanted) + "\n", offline=True)
        rows = (line.split() for line in output.splitlines() if not line.startswith("commit "))
        return {sha: Commit(datetime.fromtimestamp(int(seconds), timezone.utc), tree, tuple(parents))
                for sha, seconds, tree, *parents in rows}

    def changed_paths(self, trees: Collection[tuple[str, str]]) -> dict[tuple[str, str], list[str]]:
        if not trees:
            return {}
        try:
            output = git(self.root, "diff-tree", "--stdin", "-r", "-z", "--name-only",
                         stdin="".join(f"{old} {new}\n" for old, new in sorted(set(trees))), offline=True)
        except subprocess.CalledProcessError:
            return {}
        changes: dict[tuple[str, str], list[str]] = {}
        paths: list[str] = []
        for entry in output.split("\0"):
            # A pair's line ends with a newline, not NUL, so it is stuck to the first path after it.
            while header := TREE_PAIR.match(entry):
                paths = changes.setdefault((header[1], header[2]), [])
                entry = entry[header.end():]
            if entry:
                paths.append(entry)
        return changes

    def _ask(self, *args: str) -> str | None:
        try:
            return git(self.root, *args, offline=True).strip()
        except subprocess.CalledProcessError:
            return None


class CodeHistory:
    """The commits of the runs, and the default branch's main line: its tip and first parents."""

    def __init__(self, reader: CodeReader, shas: Collection[str], default_branch: str | None,
                 default_pushes: Iterable[RunWithoutAttemptV1] = ()) -> None:
        """`default_pushes` are the push runs of the default branch, with their commits among `shas`."""
        self._reader = reader
        self.default_tip = reader.tip(default_branch) if default_branch else None
        self.commits = reader.commits({*shas, self.default_tip} if self.default_tip else set(shas))
        self.unread_changes = 0
        self._default_pushes = sorted(default_pushes, key=attrgetter("created_at", "id"))
        self._order = {sha: place for place, sha in enumerate(self.commits)}
        self._main: list[str] = []
        sha = self.default_tip
        while sha in self.commits:
            self._main.append(sha)
            sha = next(iter(self.commits[sha].parents), None)
        self._main_places = {sha: place for place, sha in enumerate(self._main)}
        # The place on the main line of the newest main-line commit that each commit contains.
        self._bases: dict[str, int | None] = dict(self._main_places)

    def main_base(self, sha: str) -> str | None:
        """Where `sha` left the main line, or last merged it. Nothing for a commit on the main line itself."""
        if sha not in self.commits or sha in self._main_places:
            return None
        place = self._base_place(sha)
        return None if place is None else self._main[place]

    def _base_place(self, sha: str) -> int | None:
        waiting = [sha]
        while waiting:
            parents = [parent for parent in self.commits[waiting[-1]].parents if parent in self.commits]
            if unknown := [parent for parent in parents if parent not in self._bases]:
                waiting += unknown
                continue
            places = (self._bases[parent] for parent in parents)
            self._bases[waiting.pop()] = min((place for place in places if place is not None), default=None)
        return self._bases[sha]

    def contains(self, sha: str, ancestor: str) -> bool:
        if sha not in self.commits or ancestor not in self.commits:
            return False
        waiting, seen = [sha], {sha}
        while waiting:
            current = waiting.pop()
            if current == ancestor:
                return True
            for parent in self.commits[current].parents:
                # Children come before parents, so nothing listed after the ancestor can lead to it.
                if parent not in seen and self._order.get(parent, len(self._order)) <= self._order[ancestor]:
                    seen.add(parent)
                    waiting.append(parent)
        return False

    def tested_tree(self, run: RunWithoutAttemptV1) -> str | None:
        """The files the run worked on, when the checkout can name them."""
        if run.head_sha not in self.commits:
            return None
        tree = self.commits[run.head_sha].tree
        if run.event in ("push", "merge_group"):
            return tree
        if run.event != "pull_request" or (base := self.main_base(run.head_sha)) is None:
            return None
        place = self._main_places[base]
        pushed = bisect_right(self._default_pushes, run.created_at, key=attrgetter("created_at"))
        # Places count back from the tip, so a smaller place is a newer commit.
        if pushed and self._main_places.get(self._default_pushes[pushed - 1].head_sha, -1) < place:
            return None  # The base held a commit that the head lacks, or one that is not on the main line here.
        # GitHub tests the head merged into the base. That equals the head's own files only while the base
        # holds nothing that the head lacks: until the next main-line commit.
        moved = place > 0 and self.commits[self._main[place - 1]].committed_at <= run.created_at
        return None if moved else tree

    def documentation_only(self, pairs: Collection[tuple[str, str]]) -> set[tuple[str, str]]:
        """The (base, commit) pairs that differ, and only in documentation."""
        trees = {(base, sha): (self.commits[base].tree, self.commits[sha].tree) for base, sha in set(pairs)
                 if base in self.commits and sha in self.commits}
        changes = self._reader.changed_paths(set(trees.values()))
        self.unread_changes = sum(pair not in changes for pair in trees.values())
        return {commits for commits, pair in trees.items()
                if changes.get(pair) and all(map(is_documentation, changes[pair]))}


def is_documentation(path: str) -> bool:
    place = PurePosixPath(path.lower())
    folders = place.parts[:-1]
    if PROGRAM_FOLDERS.intersection(folders):
        return False
    pictured = place.suffix in PICTURE_SUFFIXES and folders[:1] and folders[0] in DOCUMENTATION_FOLDERS
    return place.suffix in DOCUMENTATION_SUFFIXES or bool(pictured) or place.name in DOCUMENTATION_NAMES
