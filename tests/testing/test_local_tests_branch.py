"""The branch that holds the reports of `ci-esta local-tests`: keeping, pushing, reading, and foreign content."""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.testing.git_repo import commit, git, write
from tests.testing.local_tests_repo import (  # noqa: F401
    BRANCH,
    EVIL,
    GIT_CONFIG,
    as_file,
    clock,
    clone,
    command_that,
    encoded,
    hook,
    ids,
    isolated_fixture,
    local_fixture,
    path_for,
    plant,
    project_fixture,
    report,
    report_files,
    reports,
    seed_fixture,
    snapshot,
    start,
    tip,
    with_remote,
)

PASS = command_that()
CLI = [sys.executable, "-m", "ci_esta.cli", "local-tests"]
posix = pytest.mark.skipif(os.name != "posix", reason="Git starts the signing program directly")


def another_worktree(repo: Path) -> Path:
    git(repo, "worktree", "add", "-q", "-b", "side", str(repo.parent / "side"))
    return repo.parent / "side"


def detached(repo: Path) -> Path:
    git(repo, "checkout", "-q", "--detach")
    return repo


def split_index(repo: Path) -> Path:
    git(repo, "config", "core.splitIndex", "true")
    git(repo, "update-index", "--split-index")
    return repo


@pytest.mark.parametrize("prepare", [split_index, detached, another_worktree],
                         ids=["branch-and-split-index", "detached", "worktree"])
def test_checkout_settings_and_refs_stay_byte_for_byte(project, tmp_path, local, prepare) -> None:
    with_remote(project)
    where = prepare(project)
    for name in ("pre-commit", "commit-msg"):
        hook(project, name, "exit 1")
    os.utime(where / "app.py", (1, 1))  # an ordinary `git status` would now write the index again
    before = snapshot(tmp_path, without=BRANCH)

    for args in (["run", "--", *PASS], ["run", "--push", "--", *PASS], ["check"]):
        assert local(where, *args).code == 0
    assert snapshot(tmp_path, without=BRANCH) == before


def test_a_call_from_a_hook_uses_the_same_repository_and_leaves_its_index(project, local, monkeypatch) -> None:
    before = snapshot(project, without=BRANCH)
    monkeypatch.setenv("GIT_DIR", ".git")
    monkeypatch.setenv("GIT_INDEX_FILE", ".git/index")
    assert local(project, "run", "--", *PASS).code == 0
    assert local(project, "check").code == 0
    assert snapshot(project, without=BRANCH) == before


def test_the_branch_shares_nothing_with_the_code_and_explains_itself(project, tmp_path, local) -> None:
    remote = with_remote(project)
    assert local(project, "run", "--push", "--", *PASS).code == 0
    assert git(project, "ls-tree", "--name-only", BRANCH).splitlines() == ["README.md", "reports"]
    assert subprocess.run(["git", "-C", str(project), "merge-base", "main", BRANCH]).returncode == 1

    readme = git(project, "show", f"{BRANCH}:README.md")
    assert "never" in readme.lower() and "merge" in readme
    lines = [line for line in readme.splitlines() if line.startswith("git ")]
    if not shutil.which("sh"):
        pytest.skip("the commands in the README need a POSIX shell")
    reader = clone(remote, tmp_path / "reader")
    fetched, shown, _ = [look(reader, line) for line in lines]
    assert '"commit": "{}"'.format(ids(project)[0]) in shown
    git(reader, "commit", "-q", "--amend", "-m", "other")
    _, shown, same_files = [look(reader, line) for line in lines]
    assert shown == "" and list(reports(project))[0] in same_files


def look(repo: Path, line: str) -> str:
    return subprocess.run(["sh", "-c", line], cwd=repo, stdout=subprocess.PIPE, text=True).stdout


def test_reports_are_pushed_only_when_asked_and_then_all_of_them(project, local) -> None:
    remote = with_remote(project)
    before = snapshot(remote)
    for number in "12":
        ran = local(project, "run", "--", *PASS, number)
        assert ran.code == 0 and "only in this clone" in ran.err
    assert snapshot(remote) == before

    for sent in (3, 1):
        ran = local(project, "run", "--push", "--", *PASS, f"push-{sent}")
        assert ran.code == 0 and f"pushed {sent} " in ran.err and "to origin" in ran.err
    assert len(reports(remote)) == 4 and report_files(remote) == report_files(project)


def test_two_clones_join_and_keep_what_is_on_the_remote(project, tmp_path, local) -> None:
    remote = with_remote(project)
    other = clone(remote, tmp_path / "other")
    times = ("10:00:00", "10:00:01")

    assert local(project, "run", "--push", "--", *PASS, "a", now=clock(*times)).code == 0
    tips = [tip(remote), plant(remote, {"README.md": b"changed\n"})]
    assert local(other, "run", "--push", "--", *PASS, "b", now=clock(*times)).code == 0
    tips.append(tip(remote))
    assert local(project, "run", "--push", "--", *PASS, "c", now=clock(*times)).code == 0

    assert sorted(stored["command"][-1] for stored in reports(remote).values()) == ["a", "b", "c"]
    assert git(remote, "show", f"{BRANCH}:README.md") == "changed"
    for earlier in tips:
        git(remote, "merge-base", "--is-ancestor", earlier, BRANCH)


def test_a_report_removed_on_the_remote_is_not_brought_back(project, local) -> None:
    remote = with_remote(project)
    assert local(project, "run", "--push", "--", *PASS, "old").code == 0
    (old,) = reports(remote)
    plant(remote, {old: None})
    assert local(project, "run", "--push", "--", *PASS, "new").code == 0
    assert [stored["command"][-1] for stored in reports(remote).values()] == ["new"]


@pytest.mark.parametrize("lost, code", [(8, 0), (15, 125)])
def test_a_lost_race_is_joined_and_pushed_again(project, local, lost, code) -> None:
    """The hook runs after Git has read the remote, so another report that arrives then makes this push fail."""
    remote = with_remote(project)
    git(remote, "config", "receive.denyNonFastForwards", "true")
    for number in range(1, lost + 1):
        rival = as_file(report(project, command=["rival", str(number)]))
        plant(remote, rival, ref=f"refs/rivals/{number}", onto=f"refs/rivals/{number - 1}")
    hook(project, "pre-push", f"""
echo tried >> ../tries
n=$(($(wc -l < ../tries)))
there="git --git-dir={remote.as_posix()}"
if $there rev-parse -q --verify refs/rivals/$n > /dev/null; then $there update-ref refs/heads/{BRANCH} refs/rivals/$n; fi
exit 0""")
    ran = local(project, "run", "--push", "--", *PASS)

    assert ran.code == code, ran.err
    tries = len((project.parent / "tries").read_text().splitlines())
    git(remote, "merge-base", "--is-ancestor", f"refs/rivals/{min(tries, lost)}", BRANCH)
    mine = [stored["commit"] for stored in reports(project).values() if stored["command"] == PASS]
    assert mine == [ids(project)[0]]
    if code == 0:
        assert tries == lost + 1 and len(reports(remote)) == lost + 1
        assert git(remote, "rev-list", "--merges", "--count", BRANCH) == "1"
    else:
        assert "only in this clone" in ran.err and tries < lost


def test_reports_that_arrive_together_are_all_kept(project, tmp_path) -> None:
    """Three of the six runs share a clone, as agents in worktrees of one repository do."""
    remote = with_remote(project)
    together = tmp_path / "together"
    together.mkdir()
    wait = command_that(does=f"""
import time
here, until = pathlib.Path({str(together)!r}), time.monotonic() + 60
(here / sys.argv[1]).touch()
while len(list(here.iterdir())) < 6 and time.monotonic() < until:
    time.sleep(0.01)
""")
    places = [*[project] * 3, *(clone(remote, tmp_path / f"clone-{number}") for number in range(3))]
    running = [
        subprocess.Popen([*CLI, "run", "--push", "--", *wait, str(number)], cwd=place, stderr=subprocess.PIPE, text=True)
        for number, place in enumerate(places)
    ]
    errors = [process.communicate(timeout=120)[1] for process in running]
    assert [process.returncode for process in running] == [0] * 6, "\n".join(errors)
    assert sorted(stored["command"][-1] for stored in reports(remote).values()) == list("012345")


def test_another_process_that_fetches_in_this_clone_does_not_stop_a_push(project, tmp_path, local) -> None:
    """Git asks this hook for the pack of a fetch, after it has read the ref that the fetch will move."""
    remote = with_remote(project)
    plant(remote, as_file(report(project)))
    assert local(project, "check").code == 0
    plant(remote, as_file(report(project, exit_code=1)))
    write(tmp_path, "pack", f"""
if mkdir {tmp_path.as_posix()}/moved; then
  git --git-dir={project.as_posix()}/.git update-ref refs/remotes/origin/{BRANCH} refs/heads/main
fi 2> /dev/null
exec "$@"
""")
    write(tmp_path, "gitconfig", f"{GIT_CONFIG}[uploadpack]\npackObjectsHook = sh {tmp_path.as_posix()}/pack\n")
    ran = local(project, "run", "--push", "--", *PASS)
    assert (tmp_path / "moved").exists()
    assert ran.code == 0, ran.err
    assert len(reports(remote)) == 3


@pytest.mark.parametrize("ends_with, code", [(0, 125), (3, 3)])
def test_a_push_that_a_hook_refuses_keeps_the_report_for_the_next(project, tmp_path, local, ends_with, code) -> None:
    remote = with_remote(project)
    hook(project, "pre-push", "echo tried >> ../tries; echo not-on-fridays >&2; exit 1")
    ran = local(project, "run", "--push", "--", *command_that(ends_with))
    assert ran.code == code and "not-on-fridays" in ran.err and "only in this clone" in ran.err
    assert (tmp_path / "tries").read_text().split() == ["tried"]
    assert len(reports(project)) == 1 and not tip(remote)

    hook(project, "pre-push", "exit 0")
    assert "pushed 2 " in local(project, "run", "--push", "--", *PASS, "again").err
    assert len(reports(remote)) == 2


def test_a_push_without_a_remote_folder_keeps_the_report(project, local) -> None:
    with_remote(project).rename(project.parent / "moved")
    ran = local(project, "run", "--push", "--", *PASS)
    assert ran.code == 125 and "only in this clone" in ran.err
    assert len(reports(project)) == 1


@pytest.mark.parametrize("names, options, used", [
    (["upstream"], [], "upstream"),
    (["a", "b"], ["--remote", "b"], "b"),
    (["fork", "origin"], [], "origin"),
])
def test_the_remote_is_the_named_one_then_origin_then_the_only_one(project, local, names, options, used) -> None:
    remotes = {name: with_remote(project, name) for name in names}
    ran = local(project, "run", "--push", *options, "--", *PASS)
    assert ran.code == 0 and f"to {used}" in ran.err
    assert [name for name, remote in remotes.items() if tip(remote)] == [used]
    found = local(project, "check", *options)
    assert found.code == 0 and f"on {used}" in found.out


@pytest.mark.parametrize("option", ["--depth=1", "--single-branch"])
def test_a_partial_clone_finds_and_adds_reports(project, tmp_path, local, option) -> None:
    write(project, "app.py", "x = 2\n")
    commit(project)
    remote = with_remote(project)
    plant(remote, as_file(report(project)))
    partial = clone(remote.as_uri(), tmp_path / "partial", option)
    before = snapshot(partial, without=BRANCH)

    found = local(partial, "check")
    assert found.code == 0 and "on origin" in found.out
    assert local(partial, "run", "--push", "--", *PASS).code == 0
    assert len(reports(remote)) == 2
    assert snapshot(partial, without=BRANCH) == before


@pytest.mark.parametrize("settings, name", [(GIT_CONFIG, "Dana Tester"), ("", "Sam Other")], ids=["config", "environment"])
def test_the_author_is_the_one_git_was_given(project, tmp_path, local, monkeypatch, settings, name) -> None:
    write(tmp_path, "gitconfig", settings)
    if not settings:
        for role in ("AUTHOR", "COMMITTER"):
            monkeypatch.setenv(f"GIT_{role}_NAME", name)
            monkeypatch.setenv(f"GIT_{role}_EMAIL", "dana@example.test")
    assert local(project, "run", "--", *PASS).code == 0
    author = f"{name} <dana@example.test>"
    assert git(project, "log", "--format=%an <%ae>|%cn <%ce>", BRANCH) == f"{author}|{author}"


@pytest.mark.parametrize("settings", ["", "[user]\nname = Dana Tester\n", "[user]\nemail = dana@example.test\n"],
                         ids=["nothing", "only-a-name", "only-an-email"])
def test_without_a_git_name_nothing_runs_and_git_makes_none_up(project, tmp_path, local, settings) -> None:
    write(tmp_path, "gitconfig", settings)
    before = snapshot(tmp_path)
    ran = local(project, "run", "--", *command_that(does="open('../ran', 'w').close()"))
    assert ran.code == 125 and "auto-detection is disabled" in ran.err, ran.err  # Git's words when it may not guess
    assert snapshot(tmp_path) == before


@posix
def test_every_commit_of_the_branch_is_signed_when_the_setting_asks_for_it(project, tmp_path, local) -> None:
    write(tmp_path, "sign", """#!/bin/sh
cat > /dev/null
echo '[GNUPG:] SIG_CREATED ' >&2
printf -- '-----BEGIN PGP SIGNATURE-----\\n\\nmade-up\\n-----END PGP SIGNATURE-----\\n'
""")
    (tmp_path / "sign").chmod(0o755)
    remote = with_remote(project)
    write(tmp_path, "gitconfig", f"{GIT_CONFIG}[commit]\ngpgSign = true\n[gpg]\nprogram = {tmp_path}/sign\n")
    for place in (project, clone(remote, tmp_path / "other")):
        assert local(place, "run", "--push", "--", *PASS, place.name).code == 0
    commits = git(remote, "rev-list", "--parents", BRANCH).splitlines()
    assert any(len(line.split()) == 3 for line in commits)  # the join too
    assert git(remote, "log", "--format=raw", BRANCH).count("gpgsig ") == len(commits)


def test_a_repository_with_long_ids_works(tmp_path, local) -> None:
    root = tmp_path / "long"
    root.mkdir()
    try:
        project = start(root, "--object-format=sha256")
    except subprocess.CalledProcessError:
        pytest.skip("this Git cannot make SHA-256 repositories")
    remote = with_remote(project)
    for number in "12":
        assert local(project, "run", "--push", "--", *PASS, number).code == 0
    assert all(re.fullmatch(r"reports/[0-9a-f]{64}/\w+-[0-9a-f]{12}\.json", path) for path in reports(remote))
    found = local(project, "check")
    assert found.code == 0 and found.out.count("\n- passed: ") == 2


@pytest.mark.parametrize("here, there, remote_is, code, said", [
    pytest.param(True, False, "ready", 0, "only in this clone", id="only-here"),
    pytest.param(False, True, "ready", 0, "on origin", id="only-there"),
    pytest.param(True, True, "ready", 0, "on origin", id="both"),
    pytest.param(True, False, "absent", 0, "only in this clone", id="no-remote-one-here"),
    pytest.param(True, False, "gone", 0, "only in this clone", id="unreachable-one-here"),
    pytest.param(False, True, "gone", 0, "passed", id="unreachable-seen-before"),
    pytest.param(False, False, "ready", 3, "no report: ", id="branch-not-there"),
    pytest.param(False, False, "absent", 3, "no report: ", id="no-remote"),
    pytest.param(False, False, "gone", 2, "", id="unreachable"),
    pytest.param(False, True, "emptied", 3, "no report: ", id="branch-deleted-after-a-fetch"),
])
def test_check_says_where_it_looked_and_what_it_could_not_see(
    project, local, here, there, remote_is, code, said
) -> None:
    file = as_file(report(project))
    remote = with_remote(project) if remote_is != "absent" else None
    if there:
        plant(remote, file)
        assert local(project, "check").code == 0
    if here:
        plant(project, file)
    if remote_is == "gone":
        remote.rename(project.parent / "moved")
    if remote_is == "emptied":
        git(remote, "update-ref", "-d", f"refs/heads/{BRANCH}")

    found = local(project, "check")
    assert found.code == code and said in found.out
    assert found.out.count("\n- passed: ") == (code == 0)
    assert ("no report: " in found.out) is (code == 3)
    assert bool(found.err) is (remote_is == "gone")


def test_check_answers_for_the_commit_it_is_asked_about(project, local) -> None:
    plant(project, as_file(report(project)))
    git(project, "tag", "-a", "v1", "-m", "v1")
    first = ids(project)[0]
    write(project, "app.py", "x = 2\n")
    commit(project)
    for name in ("HEAD~1", "main~1", "v1", first, first[:10]):
        assert local(project, "check", name).out.startswith(f"passed: {first[:12]}\n")
    assert local(project, "check").out.startswith(f"no report: {ids(project)[0][:12]}")


@pytest.mark.parametrize("args", [
    ["nope", "--remote", "a"], ["f" * 40, "--remote", "a"], ["HEAD:app.py", "--remote", "a"], ["--remote", "nosuch"], [],
], ids=str)
def test_check_says_when_it_cannot_tell(project, local, args) -> None:
    plant(project, as_file(report(project)))
    for name in "ab":  # two remotes and no origin: unclear unless one is named
        with_remote(project, name)
    assert local(project, "check", "--remote", "a").code == 0
    found = local(project, "check", *args)
    assert found.code == 2 and found.err and "no report: " not in found.out


def test_check_outside_a_repository_cannot_tell(tmp_path, local) -> None:
    assert local(tmp_path, "check").code == 2


def test_changes_that_are_not_committed_are_mentioned_for_the_last_commit_only(project, local) -> None:
    git(project, "commit", "-q", "--allow-empty", "-m", "same files")
    plant(project, as_file(report(project)))
    clean = {name: local(project, "check", name) for name in ("HEAD", "HEAD~1")}
    write(project, "app.py", "x = 2\n")
    assert local(project, "check", "HEAD~1") == clean["HEAD~1"]
    dirty = local(project, "check")
    assert dirty.code == 0 and dirty != clean["HEAD"]


def test_colour_settings_and_the_current_folder_do_not_change_the_answer(project, local) -> None:
    plant(project, as_file(report(project)))
    plain = local(project, "check")
    for name in ("color.ui", "color.grep"):
        git(project, "config", name, "always")
    assert plain.code == 0 and local(project / "sub", "check") == plain


# Foreign content: whoever can push can write any file to the branch.


def printable(answer) -> bool:
    return all(char == "\n" or char.isprintable() for char in answer.out + answer.err)


@pytest.mark.parametrize("changes, code, outcome", [
    ({}, 0, "passed"),
    ({"added_later": 1}, 0, "passed"),
    ({"exit_code": 1}, 1, "failed"),  # the file still says "outcome": "passed"
    ({"checkout_changed": True}, 1, "changed"),
    ({"exit_code": 1, "command": [EVIL, "c" * 9000], "directory": EVIL, "system": EVIL,
      "tests": {"total": 1, "failed": 1, "skipped": 0, "failed_names": [EVIL], "passed": 0}}, 1, "failed"),
], ids=["as-written", "unknown-field", "claimed-outcome", "claimed-outcome-changed", "hostile-text"])
def test_the_result_is_worked_out_from_the_file_and_shown_safely(project, local, changes, code, outcome) -> None:
    plant(project, as_file(report(project, **changes)))
    found = local(project, "check")
    assert found.code == code and f"\n- {outcome}: " in found.out and "not counted: " not in found.out
    assert printable(found) and max(map(len, found.out.splitlines())) < 1000
    assert [line for line in found.out.splitlines() if "forged" in line and line.startswith("passed")] == []


NO_COUNTS = {"total": 1, "failed": 0, "skipped": 0, "failed_names": [], "passed": 1}


def edited(old: dict, **changes: object) -> dict[str, bytes]:
    """The content changed by hand, the name kept."""
    ((path, _),) = as_file(old).items()
    return {path: encoded(old | changes)}


def raw(template: bytes):
    def files(good: dict) -> dict[str, bytes]:
        content = template % good["tree"].encode()
        return {path_for(content, good["commit"]): content}

    return files


def changed(**changes: object):
    return lambda good: as_file(good | changes)


def renamed(name: str):
    return lambda good: {f"reports/{good['commit']}/{name}": encoded(good)}


@pytest.mark.parametrize("files", [
    pytest.param(lambda good: edited(good | {"exit_code": 1, "outcome": "failed"}, outcome="passed"), id="edited-outcome"),
    pytest.param(lambda good: edited(good | {"exit_code": 1}, exit_code=0), id="edited-exit-code"),
    pytest.param(lambda good: {next(iter(as_file(good))).replace(good["commit"], "a" * 40): encoded(good)}, id="other-folder"),
    pytest.param(lambda good: as_file(good | {"tree": "b" * 40, "added_later": good["tree"]}), id="other-tree"),
    pytest.param(renamed("notes.json"), id="other-name"),
    pytest.param(renamed(f"{EVIL}.json"), id="hostile-name", marks=pytest.mark.skipif(
        os.name != "posix", reason="Git for Windows refuses control characters in a file name")),
    pytest.param(raw(b"not JSON: %s"), id="not-json"),
    pytest.param(raw(b'["%s"]'), id="list"),
    pytest.param(raw(b'{"tree": "%s", "more": ' + b"[" * 100_000), id="nested"),
    pytest.param(raw(b'{"tree": "%s", "more": "\xff\xfe"}'), id="not-utf-8"),
    pytest.param(changed(schema_version="ci-esta/local-tests/v2"), id="other-version"),
    pytest.param(changed(command=[]), id="no-command"),
    pytest.param(changed(exit_code=-1), id="negative-exit-code"),
    pytest.param(changed(tests=NO_COUNTS | {"failed": 2}), id="more-failed-than-tests"),
    pytest.param(changed(tests=NO_COUNTS | {"failed": 1, "skipped": 1}), id="more-parts-than-tests"),
    pytest.param(changed(tests=NO_COUNTS | {"skipped": -1}), id="negative-count"),
    pytest.param(changed(started_at="2026-12-31T10:02:05"), id="time-without-zone"),
    pytest.param(changed(padding="x" * 5_000_000), id="five-megabytes"),
])
def test_a_file_that_does_not_read_as_a_report_is_named_and_never_counts(project, local, files) -> None:
    plant(project, files(report(project)))
    before = snapshot(project)
    found = local(project, "check")
    assert found.code in (1, 3) and not found.out.startswith("passed")
    assert "not counted: " in found.out and "\n- " not in found.out
    assert printable(found)
    assert snapshot(project) == before


@pytest.mark.parametrize("mode", ["120000", "100755"])
def test_only_an_ordinary_file_counts(project, local, mode) -> None:
    plant(project, as_file(report(project)), mode=mode)
    found = local(project, "check")
    assert found.code in (1, 3) and "\n- " not in found.out


def test_a_report_copied_to_a_commit_with_other_files_says_nothing_about_it(project, local) -> None:
    good = report(project)
    write(project, "app.py", "x = 2\n")
    commit(project)
    ((path, content),) = as_file(good).items()
    plant(project, {path.replace(good["commit"], ids(project)[0]): content})
    assert local(project, "check").code == 3


def test_a_foreign_file_at_the_top_stops_a_push_but_not_a_look(project, local) -> None:
    remote = with_remote(project)
    there = plant(remote, {".github/workflows/x.yml": b"on: push\n", **as_file(report(project))})
    assert local(project, "check").code == 0
    assert local(project, "run", "--push", "--", *PASS).code == 125
    assert tip(remote) == there
