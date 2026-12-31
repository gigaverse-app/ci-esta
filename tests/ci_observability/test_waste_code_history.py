"""`ci-esta waste`: what a checkout proves about the files a run tested, on a described history and on real Git."""

import json
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest

from ci_esta.ci_observability.waste import code_history
from ci_esta.ci_observability.waste.cli import main
from ci_esta.ci_observability.waste.code_history import CodeHistory, Commit, GitReader, is_documentation
from ci_esta.ci_observability.waste.history import RunLineV1
from ci_esta.ci_observability.waste.models import Cause, WasteReportV1
from ci_esta.git import git as run_git
from tests.ci_observability.waste_builders import (
    EIGHT,
    EXAMPLE,
    EXAMPLE_RUNS,
    HISTORY,
    NINE,
    SEVEN,
    ZERO,
    A,
    B,
    C,
    D,
    E,
    F,
    FakeReader,
    at,
    changed,
    claims,
    missing,
    report_of,
    run,
    save,
    work,
)
from tests.testing.git_repo import commit, git, write


def described(reader=None):
    return CodeHistory(reader or FakeReader(), list(HISTORY), "main")


@pytest.mark.parametrize(("path", "expected"), [
    *((path, True) for path in ("README.md", "docs/a/b.rst", "docs/logo.svg", "LICENSE", "src/pkg/README.MD")),
    *((path, False) for path in ("docs/conf.py", "mkdocs.yml", "assets/logo.svg", "tests/fixtures/a.md",
                                 "prompts/system.md", "requirements.txt", "src/a.py")),
])
def test_is_documentation(path, expected):
    assert is_documentation(path) is expected


@pytest.mark.parametrize(("sha", "expected"), [
    pytest.param(B, ZERO, id="first commit's child"),
    pytest.param(D, C, id="later branch"),
    pytest.param(EIGHT, C, id="a branch that merged the default one takes the newer base"),
    pytest.param(C, None, id="on the default branch itself"),
    pytest.param(NINE, None, id="not in the checkout"),
])
def test_main_base(sha, expected):
    merged = {EIGHT: Commit(at("11:00"), "t8", (A, C))}
    assert described(FakeReader(history=merged | HISTORY)).main_base(sha) == expected


def test_main_base_after_a_merge_commit():
    """Merging the branch puts its commits in the default branch's history, but not on its main line."""
    merge = {SEVEN: Commit(at("12:00", 11), "t7", (C, B))}
    assert described(FakeReader(history=merge | HISTORY, tips={"main": SEVEN})).main_base(B) == ZERO


@pytest.mark.parametrize(("sha", "ancestor", "expected"), [
    (F, ZERO, True), (E, F, False), (F, NINE, False), (F, F, True),
])
def test_contains(sha, ancestor, expected):
    assert described().contains(sha, ancestor) is expected


@pytest.mark.parametrize(("line", "expected"), [
    pytest.param(EXAMPLE_RUNS[103], "tb", id="push"),
    pytest.param(changed(EXAMPLE_RUNS[103], event="merge_group"), "tb", id="merge queue"),
    pytest.param(EXAMPLE_RUNS[102], "tb", id="pull request"),
    pytest.param(changed(EXAMPLE_RUNS[103], event="schedule"), None, id="schedule"),
])
def test_tested_tree(line, expected):
    assert described().tested_tree(RunLineV1.model_validate(line).run) == expected


def test_changes_are_asked_in_one_call():
    reader = FakeReader()
    assert described(reader).documentation_only([(C, D), (C, E), (C, F)]) == {(C, D)}
    assert [set(pairs) for pairs in reader.asked] == [{("tb", "td"), ("tb", "te"), ("tb", "tf")}]


# Real Git


@pytest.fixture
def commit_at(monkeypatch):
    """Commit the working tree at a given moment."""

    def dated(root, moment):
        for name in ("GIT_AUTHOR_DATE", "GIT_COMMITTER_DATE"):
            monkeypatch.setenv(name, moment.isoformat())
        return commit(root)

    return dated


def new_repository(root: Path, branch: str = "main") -> Path:
    root.mkdir()
    git(root, "init", "-q", "-b", branch)
    return root


def tree(root: Path, sha: str) -> str:
    return git(root, "rev-parse", f"{sha}^{{tree}}")


def clone(source: Path, target: Path, *options: str) -> Path:
    """Clone through a URL, because Git ignores `--depth` and `--filter` for a plain local path."""
    subprocess.run(["git", "clone", "-q", *options, source.as_uri(), str(target)], check=True, capture_output=True)
    return target


#: What each commit of `HISTORY` changes, and on which branch.
STORY = {
    ZERO: ("main", "src/a.py", "first"),
    A: ("cart", "src/a.py", "half"),
    B: ("cart", "src/a.py", "whole"),
    C: ("main", "src/a.py", "whole"),
    D: ("guide", "docs/guide.md", "words"),
    E: ("search", "src/search.py", "find"),
    F: ("main", "src/a.py", "more"),
}


@pytest.fixture
def story(tmp_path, commit_at):
    """`HISTORY` as a real repository, with the id of each of its commits."""
    root = new_repository(tmp_path / "source")
    ids: dict[str, str] = {}
    for sha, (branch, path, content) in STORY.items():
        if parents := HISTORY[sha].parents:
            git(root, "checkout", "-q", "-B", branch, ids[parents[0]])
        write(root, path, content)
        ids[sha] = commit_at(root, HISTORY[sha].committed_at)
    return root, ids


def on(ids, lines):
    """The same runs, of the real commits."""
    return [changed(line, head_sha=ids[line["run"]["head_sha"]]) for line in lines]


def test_reader_reads_a_small_history(story):
    """An id that isn't in the checkout is absent, and an option is no commit: `--all` would add the other branches."""
    root, ids = story
    commits = GitReader(root).commits({ids[B], ids[C], NINE, "--all"})
    assert set(commits) == {ids[ZERO], ids[A], ids[B], ids[C]}
    order = list(commits)
    assert order.index(ids[B]) < order.index(ids[A]) < order.index(ids[ZERO]) > order.index(ids[C])
    assert commits[ids[C]] == Commit(HISTORY[C].committed_at, tree(root, ids[C]), (ids[ZERO],))
    assert commits[ids[B]].tree == commits[ids[C]].tree != commits[ids[A]].tree


def test_changed_paths_keep_odd_names(tmp_path):
    root = new_repository(tmp_path / "source")
    write(root, "src/a.py", "the same text before and after\n")
    write(root, "gone.txt", "gone")
    before = tree(root, commit(root))
    git(root, "rm", "-q", "gone.txt")
    write(root, "docs/two words.md")
    write(root, "docs/café.md", "é")
    git(root, "mv", "src/a.py", "docs/a.md")
    after = tree(root, commit(root))
    answers = GitReader(root).changed_paths({(before, after), (before, before), (NINE, after)})
    assert {pair: sorted(paths) for pair, paths in answers.items()} == {
        (before, after): ["docs/a.md", "docs/café.md", "docs/two words.md", "gone.txt", "src/a.py"],
        (before, before): [],
    }


def test_tip_and_default_branch(tmp_path):
    root = new_repository(tmp_path / "source", "trunk")
    write(root, "a.py")
    head = commit(root)
    local, copy = GitReader(root), GitReader(clone(root, tmp_path / "copy"))
    assert (local.default_branch(), local.tip("trunk"), local.tip("other")) == (None, head, None)
    assert (copy.default_branch(), copy.tip("trunk")) == ("trunk", head)


def test_not_a_checkout(tmp_path):
    with pytest.raises(ValueError) as caught:
        GitReader(tmp_path)
    assert str(caught.value) == f"{tmp_path} is not a readable Git checkout"


def test_a_shallow_clone_claims_nothing_it_cannot_know(story, tmp_path):
    root, ids = story
    reader = GitReader(clone(root, tmp_path / "shallow", "--depth", "1", "--branch", "main"))
    assert reader.is_shallow()
    report = report_of(*on(ids, EXAMPLE), reader=reader, default_branch="main")
    assert [fix.cause for fix in report.fixes] == [Cause.SUPERSEDED, Cause.DUPLICATE_TRIGGER]
    assert "fetch --unshallow origin" in missing(report)["shallow"].remedy


def absent_objects(root: Path) -> list[str]:
    listed = git(root, "rev-list", "--objects", "--all", "--missing=print").splitlines()
    return [line for line in listed if line.startswith("?")]


def test_a_partial_clone_is_never_filled_from_the_network(story, tmp_path):
    """Git would fetch missing trees to compare them, and its settings allow that here."""
    root, ids = story
    git(root, "config", "uploadpack.allowFilter", "true")
    partial = clone(root, tmp_path / "partial", "--filter=tree:0", "--no-checkout")
    git(partial, "config", "protocol.file.allow", "always")
    absent = absent_objects(partial)
    assert absent
    assert GitReader(partial).changed_paths({(tree(root, ids[C]), tree(root, ids[D]))}) == {}
    assert absent_objects(partial) == absent


def test_git_processes_do_not_grow_with_the_runs(tmp_path, monkeypatch):
    """Nor does any of them use the network."""
    root = new_repository(tmp_path / "source")
    lines = []
    for index in range(40):
        write(root, f"docs/{index}.md")
        created = at("10:00") + timedelta(hours=index)
        lines.append(run(index + 1, "push", "main", commit(root), created, work(60, start=created)))
    calls = []

    def counted(*args, **options):
        assert options.get("offline") is True
        calls.append(args)
        return run_git(*args, **options)

    monkeypatch.setattr(code_history, "git", counted)

    def processes(some):
        calls.clear()
        report = report_of(*some, reader=GitReader(root), default_branch="main")
        assert [fix.runs for fix in report.fixes] == [len(some) - 1]
        return len(calls)

    assert processes(lines[:2]) == processes(lines) > 0


def test_git_passes_input(tmp_path):
    root = new_repository(tmp_path / "source")
    write(root, "x.txt", "x")
    assert run_git(root, "hash-object", "--stdin", stdin="x") == run_git(root, "hash-object", "x.txt")


@pytest.fixture
def git_calls(monkeypatch):
    """The options of every process, which still runs."""
    start, calls = subprocess.run, []

    def recorded(command, **options):
        calls.append(options)
        return start(command, **options)

    monkeypatch.setattr(subprocess, "run", recorded)
    return calls


def test_git_gets_its_input_as_unchanged_bytes(tmp_path, git_calls):
    """Checked on the call, because only Windows changes line ends in text mode."""
    run_git(tmp_path, "version", stdin="a\nb\r\né\udcff\n")
    assert [call["input"] for call in git_calls] == [b"a\nb\r\n\xc3\xa9\xff\n"]


@pytest.mark.parametrize(("options", "expected"), [
    ({"offline": True}, {"GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}), ({}, {}),
], ids=["offline", "default"])
def test_git_goes_offline_only_when_asked(tmp_path, monkeypatch, git_calls, options, expected):
    """Checked on the call, because a Git that never needs the network behaves the same either way."""
    variables = ("GIT_NO_LAZY_FETCH", "GIT_ALLOW_PROTOCOL")
    for name in variables:
        monkeypatch.delenv(name, raising=False)
    run_git(tmp_path, "version", **options)
    assert [{name: call["env"][name] for name in variables if name in call["env"]} for call in git_calls] == [expected]


def test_the_example_on_a_real_repository(story, tmp_path, capsys):
    """The command, from a file and a clone to the same four fixes as on the described history."""
    root, ids = story
    git(root, "checkout", "-q", "main")
    runs = save(tmp_path / "runs.jsonl", on(ids, EXAMPLE))
    assert main([runs, "--root", str(clone(root, tmp_path / "copy")), "--json"]) == 0
    report = WasteReportV1.model_validate(json.loads(capsys.readouterr().out))
    assert claims(report) == [
        (Cause.SAME_CODE, 600, [(103, 102)]),
        (Cause.DOCUMENTATION_ONLY, 540, [(104, None)]),
        (Cause.SUPERSEDED, 360, [(101, 102)]),
        (Cause.DUPLICATE_TRIGGER, 300, [(105, 106)]),
    ]
    assert report.missing == []
