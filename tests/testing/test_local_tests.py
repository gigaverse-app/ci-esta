"""`ci-esta local-tests`: what a run records, what it refuses, and what `check` makes of it."""

import json
import os
import platform
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from ci_esta.testing import local_tests
from tests.testing.git_repo import commit, git, write
from tests.testing.local_tests_repo import (  # noqa: F401
    BRANCH,
    as_file,
    clock,
    clone,
    command_that,
    encoded,
    ids,
    isolated_fixture,
    junit_xml,
    local_fixture,
    path_for,
    plant,
    project_fixture,
    report,
    report_files,
    reports,
    seed_fixture,
    snapshot,
    tip,
    with_remote,
)

EDIT = "open('app' '.py', 'a').write('y = 2')"
NOTICE = "information for people, not proof"
posix = pytest.mark.skipif(os.name != "posix", reason="POSIX signals, scripts and byte arguments")


def test_a_report_counts_for_the_files_it_tested_and_ends_with_the_next_change(project, tmp_path, local) -> None:
    remote = with_remote(project)
    before = git(project, "log", "--format=raw", "main")

    ran = local(project, "run", "--push", "--", *command_that(junit=junit_xml(passed=2, skipped=1)))
    assert ran.code == 0, ran.err
    assert "3 tests: 2 passed, 0 failed, 1 skipped" in ran.err and NOTICE in ran.err

    other = clone(remote, tmp_path / "other")
    found = local(other, "check")
    assert found.code == 0 and found.out.startswith(f"passed: {ids(other)[0][:12]}\n")
    for words in ("3 tests: 2 passed, 0 failed, 1 skipped", "for this commit", "on origin", NOTICE):
        assert words in found.out

    git(other, "commit", "-q", "--amend", "-m", "other")
    found = local(other, "check")
    assert found.code == 0 and "which has the same files" in found.out

    write(other, "app.py", "x = 2\n")
    commit(other)
    found = local(other, "check")
    assert found.code == 3 and found.out.startswith(f"no report: {ids(other)[0][:12]}")

    assert git(project, "log", "--format=raw", "main") == git(remote, "log", "--format=raw", "main") == before


def test_the_report_holds_exactly_the_described_fields(project, local) -> None:
    command = command_that(junit=junit_xml(passed=2, skipped=1))
    ran = local(project, "run", "--", *command, now=clock("10:02:05.900000", "10:03:17"))

    assert (ran.code, ran.out) == (0, "")
    expected = report(
        project, command=command, system=f"{platform.system()} {platform.machine()}",
        tests={"total": 3, "failed": 0, "skipped": 1, "failed_names": [], "passed": 2},
    )
    assert report_files(project) == {path_for(encoded(expected), expected["commit"]): encoded(expected)}


@pytest.mark.parametrize("command, code, outcome, said", [
    pytest.param(command_that(7), 7, "failed", "not known", id="exit-code"),
    pytest.param(command_that(junit=junit_xml(2, failed=1)), 125, "failed", "3 tests: 2 passed, 1 failed, 0 skipped", id="junit"),
    pytest.param(command_that(5, does=EDIT), 5, "failed", "app.py", id="failed-and-changed"),
    pytest.param(command_that(does=EDIT), 125, "changed", "app.py", id="changed"),
    pytest.param(command_that(does="open('new.txt', 'w').close()"), 125, "changed", "new.txt", id="untracked"),
    pytest.param(command_that(does="os.mkdir('build'); open('build/x', 'w').close(); open('a.log', 'w').close()"),
                 0, "passed", "", id="ignored-files"),
    pytest.param(command_that(junit=junit_xml()), 125, "no-tests", "0 tests: 0 passed, 0 failed, 0 skipped", id="no-tests"),
    pytest.param(command_that(junit=junit_xml(skipped=2)), 125, "no-tests", "2 tests: 0 passed", id="all-skipped"),
    pytest.param(command_that(junit=junit_xml(passed=1)), 0, "passed", "1 tests: 1 passed", id="one-test"),
    pytest.param(command_that(), 0, "passed", "not known", id="no-junit"),
    pytest.param([*command_that(), "{junit}"], 0, "passed", "not known", id="junit-not-written"),
    pytest.param(command_that(junit="<testsuite><testcase"), 0, "passed", "not known", id="junit-cut-off"),
    pytest.param(command_that(junit="<coverage/>"), 0, "passed", "not known", id="other-xml"),
])
def test_every_run_is_recorded_with_the_outcome_that_follows_from_it(
    project, local, command, code, outcome, said
) -> None:
    ran = local(project, "run", "--", *command)

    assert ran.code == code, ran.err
    (stored,) = reports(project).values()
    own = re.search(r"\d+", command[2].splitlines()[-1])[0]
    assert (stored["outcome"], stored["exit_code"]) == (outcome, int(own))
    assert stored["checkout_changed"] is (said in ("app.py", "new.txt"))
    assert (stored["commit"], stored["tree"]) == ids(project)
    assert said in ran.err
    assert (stored["tests"] is None) is not (" tests: " in ran.err)
    assert "app.py" not in json.dumps(stored)


def test_a_commit_made_during_the_run_has_no_report(project, local) -> None:
    tested = ids(project)
    ran = local(project, "run", "--", *command_that(does=f"{EDIT}; subprocess.run(['git', 'commit', '-qam', 'late'])"))

    assert ran.code == 125 and ids(project) != tested
    (stored,) = reports(project).values()
    assert (stored["commit"], stored["tree"], stored["outcome"]) == (*tested, "changed")
    assert local(project, "check").code == 3
    assert local(project, "check", tested[0]).code == 1


def add_submodule(repo: Path) -> None:
    source = clone(repo, repo.parent / "library")
    git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), "lib")
    commit(repo)


def leave_out_sub(repo: Path) -> None:
    git(repo, "status")  # the copied files are only now known to be unchanged
    git(repo, "sparse-checkout", "set", "--no-cone", "/*", "!/sub/")
    assert not (repo / "sub").exists()


def hide(flag: str):
    def change(repo: Path) -> None:
        git(repo, "update-index", flag, "app.py")
        write(repo, "app.py", "x = 2\n")

    return change


def stage(repo: Path) -> None:
    write(repo, "staged.py")
    git(repo, "add", "staged.py")


def hide_untracked(repo: Path) -> None:
    git(repo, "config", "status.showUntrackedFiles", "no")
    write(repo, "new.py")


def change_submodule(repo: Path) -> None:
    add_submodule(repo)
    git(repo, "config", "submodule.lib.ignore", "all")
    write(repo, "lib/app.py", "x = 2\n")


def refuse_to_sign(repo: Path) -> None:
    git(repo, "config", "commit.gpgSign", "true")
    git(repo, "config", "gpg.program", str(repo.parent / "no-such-program"))


def two_remotes(repo: Path) -> None:
    with_remote(repo, "a")
    with_remote(repo, "b")


def check_out_reports(repo: Path) -> None:
    plant(repo, as_file(report(repo)))
    git(repo, "worktree", "add", "-q", str(repo.parent / "elsewhere"), BRANCH)


def not_a_checkout(repo: Path) -> None:
    (repo / ".git").rename(repo / "build")


def no_commit(repo: Path) -> None:
    not_a_checkout(repo)
    git(repo, "init", "-q")


def bare(repo: Path) -> None:
    not_a_checkout(repo)
    git(repo, "init", "-q", "--bare", str(repo))


# Outside the checkout, so that only a command that ran leaves it.
MARK = "open('../ran', 'w').close()"


@pytest.mark.parametrize("prepare", [
    pytest.param(lambda repo: None, id="clean"),
    pytest.param(leave_out_sub, id="sparse"),
    pytest.param(add_submodule, id="submodule"),
    pytest.param(lambda repo: write(repo, "build/old"), id="ignored-file"),
    pytest.param(two_remotes, id="two-remotes-without-push"),
])
def test_a_clean_checkout_is_tested(project, tmp_path, local, prepare) -> None:
    prepare(project)
    ran = local(project, "run", "--", *command_that(does=MARK))
    assert ran.code == 0 and (tmp_path / "ran").exists(), ran.err


@pytest.mark.parametrize("prepare, args", [
    pytest.param(lambda repo: write(repo, "app.py", "x = 2\n"), [], id="changed"),
    pytest.param(stage, [], id="staged"),
    pytest.param(lambda repo: write(repo, "new.py"), [], id="untracked"),
    pytest.param(lambda repo: (repo / "app.py").unlink(), [], id="deleted"),
    pytest.param(hide_untracked, [], id="untracked-hidden-by-setting"),
    pytest.param(hide("--assume-unchanged"), [], id="assume-unchanged"),
    pytest.param(hide("--skip-worktree"), [], id="skip-worktree"),
    pytest.param(change_submodule, [], id="changed-in-ignored-submodule"),
    pytest.param(no_commit, [], id="no-commit"),
    pytest.param(not_a_checkout, [], id="no-repository"),
    pytest.param(bare, [], id="bare"),
    pytest.param(refuse_to_sign, [], id="cannot-sign"),
    pytest.param(lambda repo: git(repo, "branch", BRANCH), [], id="branch-holds-code"),
    pytest.param(check_out_reports, [], id="branch-checked-out"),
    pytest.param(lambda repo: None, ["--push"], id="no-remote"),
    pytest.param(two_remotes, ["--push"], id="unclear-remote"),
    pytest.param(with_remote, ["--push", "--remote", "nosuch"], id="unknown-remote"),
    pytest.param(with_remote, ["--push", "--remote", "../origin.git"], id="remote-by-path"),
    pytest.param(with_remote, ["--push", "--remote=--upload-pack=x"], id="remote-like-an-option"),
])
def test_nothing_runs_and_nothing_changes_when_a_report_could_not_be_kept(
    project, tmp_path, local, prepare, args
) -> None:
    prepare(project)
    before = snapshot(tmp_path)
    ran = local(project, "run", *args, "--", *command_that(does=MARK))
    assert ran.code == 125 and ran.err.startswith("ci-esta local-tests: "), ran.err
    assert snapshot(tmp_path) == before


def test_a_command_that_cannot_be_found_leaves_no_report(project, local) -> None:
    assert local(project, "run", "--", "no-such-command-anywhere").code == 125
    assert not tip(project)


@pytest.mark.parametrize("args", [
    ["run"], ["run", "--"], ["run", "x"], ["run", "--passed", "--", "x"], ["run", "--note", "x", "--", "y"],
    ["check", "--", "x"], ["check", "HEAD", "--passed"],
], ids=" ".join)
def test_no_option_takes_a_result_and_a_command_is_required(project, local, args) -> None:
    assert local(project, *args).code == 2
    assert not tip(project)


def test_the_command_gets_its_arguments_folder_and_output_streams(project, tmp_path, local) -> None:
    remote = with_remote(project)
    seen = "import json; print('o' * 9); print('e' * 9, file=sys.stderr);" \
           "open('../../seen', 'w').write(json.dumps([os.getcwd(), *sys.argv[1:]]))"
    command = [*command_that(does=seen), "a", "--", "b", "--push", "--one={junit},{junit}", "{junit}"]
    ran = local(project / "sub", "run", "--", *command)

    assert ran.code == 0, ran.err
    where, *arguments, both, junit = json.loads((tmp_path / "seen").read_text())
    assert Path(where).samefile(project / "sub") and arguments == ["a", "--", "b", "--push"]
    assert both == f"--one={junit},{junit}" and not Path(junit).parent.exists()

    assert ran.out.splitlines() == ["o" * 9]
    errors = ran.err.splitlines()
    assert "e" * 9 in errors
    started = errors.index("e" * 9)
    assert any("recorded as: " in line for line in errors[:started])
    assert all(line.startswith("ci-esta local-tests: ") for line in errors if line != "e" * 9)

    ((_, content),) = report_files(project).items()
    stored = json.loads(content)
    assert (stored["command"], stored["directory"]) == (command, "sub")
    assert b"ooo" not in content and b"eee" not in content
    assert not tip(remote)


@posix
def test_a_command_ended_by_a_signal_has_the_code_a_shell_gives(project, local) -> None:
    ran = local(project, "run", "--", *command_that(does="os.kill(os.getpid(), 15)"))
    assert ran.code == 128 + signal.SIGTERM
    assert [stored["exit_code"] for stored in reports(project).values()] == [ran.code]


@posix
def test_ctrl_c_lets_the_command_clean_up_and_writes_no_report(project, tmp_path) -> None:
    slow = command_that(does="""
import time
try:
    open('../ready', 'w').close()
    time.sleep(30)
except KeyboardInterrupt:
    time.sleep(0.5)
    open('../cleaned', 'w').close()
""")
    # A background job ignores Ctrl-C and its children inherit that, so take the default back first.
    entry = "import signal, sys; signal.signal(signal.SIGINT, signal.default_int_handler);" \
            "from ci_esta.cli import main; sys.exit(main(sys.argv[1:]))"
    process = subprocess.Popen(
        [sys.executable, "-c", entry, "local-tests", "run", "--", *slow], cwd=project, start_new_session=True,
        stderr=subprocess.PIPE, text=True,
    )
    deadline = time.monotonic() + 30
    while not (tmp_path / "ready").exists() and process.poll() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    os.killpg(process.pid, signal.SIGINT)
    errors = process.communicate(timeout=30)[1]

    assert process.returncode == 130 and "Traceback" not in errors, errors
    assert (tmp_path / "cleaned").exists()
    assert not tip(project)


def test_a_second_run_adds_a_file_and_the_first_stays(project, tmp_path, local) -> None:
    command = command_that(does="sys.exit(int(open('../code').read()))")
    write(tmp_path, "code", "1")
    assert local(project, "run", "--", *command, now=clock("10:00:00", "10:00:01")).code == 1
    first = report_files(project)
    write(tmp_path, "code", "0")
    for _ in range(2):  # the same second and content again is the same file
        assert local(project, "run", "--", *command, now=clock("10:00:02", "10:00:03")).code == 0
    both = report_files(project)
    assert len(both) == 2 and first.items() < both.items()

    found = local(project, "check")
    assert found.code == 0 and outcomes(found.out) == ["passed", "failed"]


def test_names_of_failed_tests_are_bounded_and_cleaned(project, tmp_path, local, monkeypatch) -> None:
    monkeypatch.setenv("DEPLOY_SECRET", "hush-hush-1")
    write(tmp_path, "made.xml", junit_xml(failed=60, name="hush-hush-1" + "n" * 5000))
    ran = local(project, "run", "--", *command_that(does="import shutil; shutil.copy('../made.xml', sys.argv[-1])"), "{junit}")

    assert ran.code == 125
    ((_, content),) = report_files(project).items()
    counts = json.loads(content)["tests"]
    assert (counts["total"], counts["failed"], len(counts["failed_names"])) == (60, 60, 20)
    assert all(name.startswith("t::") and len(name) <= 200 for name in counts["failed_names"])
    assert b"hush" not in content


def test_neither_report_nor_commit_names_the_user_the_machine_or_a_secret(project, tmp_path, local, monkeypatch) -> None:
    home = tmp_path / "home/quillwort"
    home.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    for name in ("USER", "LOGNAME", "USERNAME"):
        monkeypatch.setenv(name, "quillwort")
    monkeypatch.setenv("ORDINARY", "value-from-outside")
    ran = local(project, "run", "--", *command_that(), str(home / "x"), str(project / "y"), "--password", "hunter2")

    assert ran.code == 0, ran.err
    text = git(project, "log", "--format=raw", "-p", BRANCH)
    private = ["quillwort", "value-from-outside", "hunter2", str(project)]
    private += [platform.node()] if len(platform.node()) >= 4 else []
    assert [word for word in private if word in text] == []
    assert "quillwort" not in ran.err and "hunter2" not in ran.err


@pytest.mark.parametrize("command, expected", [
    (["--api-key=abcd"], ["--api-key=***"]),
    (["sh", "-c", "GH_TOKEN=abc pytest -q"], ["sh", "-c", "GH_TOKEN=*** pytest -q"]),
    (["--password", "hunter2", "-q"], ["--password", "***", "-q"]),
    (["--token", "-q"], ["--token", "-q"]),
    (["postgres://u:p@h/db"], ["postgres://***@h/db"]),
    (["--say=1long-secret2"], ["--say=1***2"]),
    (["shorter", "tiny"], ["shorter", "tiny"]),
    (["a\udcff"], ["a?"]),
    *[([kept], [kept]) for kept in (
        "tests/test_token.py::test_x", "--author=me", "tests/test_api_key_rotation.py", "https://h/db",
    )],
    (["-k", "token", "-q"], ["-k", "token", "-q"]),
], ids=str)
def test_the_recorded_command_hides_what_looks_like_a_secret(tmp_path, monkeypatch, command, expected) -> None:
    monkeypatch.setenv("MY_SECRET", "long-secret")
    monkeypatch.setenv("OTHER_SECRET", "tiny")
    assert local_tests.recorded_command(command, tmp_path) == expected


@pytest.mark.parametrize("text", [
    "Authorization: Bearer abc.def",
    """curl -H 'Authorization: Bearer '"abc.def" x""",  # glued to the closing quote
])
def test_the_recorded_command_hides_a_whole_authorization_header(tmp_path, text) -> None:
    (shown,) = local_tests.recorded_command([text], tmp_path)
    assert "Authorization" in shown and "abc" not in shown and "def" not in shown


@pytest.mark.parametrize("quote", ["'", '"'])
def test_the_rest_of_a_script_after_a_quoted_header_stays_visible(tmp_path, quote) -> None:
    script = f"curl -H {quote}Authorization: Bearer abc.def{quote} https://h/x && pytest -q"
    *_, shown = local_tests.recorded_command(["sh", "-c", script], tmp_path)
    assert shown.startswith(f"curl -H {quote}Authorization") and shown.endswith(" https://h/x && pytest -q")
    assert "abc" not in shown and "def" not in shown


@pytest.mark.parametrize("path, expected", [
    ("x/al/code/tests/a.py", "./tests/a.py"),  # the checkout is in the home folder and wins
    ("x/al/code", "."),
    ("x/al/b.py", "~/b.py"),
    ("x/al", "~"),
    ("x/alice/f", None),
    ("x/al/codebase/f", "~/codebase/f"),
])
def test_the_recorded_command_shortens_whole_path_parts(tmp_path, monkeypatch, path, expected) -> None:
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path / "x/al"))
    given = str(tmp_path / path)
    shown = given if expected is None else expected.replace("/", os.sep)
    assert local_tests.recorded_command([given, f"--at={given}"], tmp_path / "x/al/code") == [shown, f"--at={shown}"]


@posix
def test_an_argument_that_is_not_utf_8_does_not_stop_the_report(project, local) -> None:
    assert local(project, "run", "--", *command_that(), "a\udcff").code == 0
    assert [stored["command"][-1] for stored in reports(project).values()] == ["a?"]


def outcomes(out: str) -> list[str]:
    return re.findall(r"^- ([a-z-]+): ", out, re.MULTILINE)


FULL, PART, FAILED = {"command": ["pytest"]}, {"command": ["pytest", "tests/a.py"]}, {"exit_code": 1}
SKIPPED = {"tests": {"total": 2, "failed": 0, "skipped": 2, "failed_names": [], "passed": 0}}


@pytest.mark.parametrize("runs, code, listed", [
    pytest.param([FULL | FAILED, PART], 1, ["passed", "failed"], id="a-part-does-not-cover-the-full-run"),
    pytest.param([FULL | FAILED, FULL], 0, ["passed", "failed"], id="same-command-passed-later"),
    pytest.param([FULL | FAILED, FULL, FULL | FAILED], 1, ["failed", "passed", "failed"], id="and-failed-again"),
    pytest.param([FULL | FAILED, FULL | {"directory": "sub"}], 1, ["passed", "failed"], id="another-directory"),
    pytest.param([FULL, PART], 0, ["passed", "passed"], id="both-passed"),
    pytest.param([FULL, FULL | {"checkout_changed": True}], 1, ["changed", "passed"], id="changed"),
    pytest.param([FULL, FULL | SKIPPED], 1, ["no-tests", "passed"], id="no-tests"),
])
@pytest.mark.parametrize("newest", [0, 1])
def test_the_newest_run_of_every_command_decides(project, local, runs, code, listed, newest) -> None:
    """Runs alternate between two commits with the same files, so the order of the folders is not that of time."""
    git(project, "tag", "first")
    git(project, "commit", "-q", "--amend", "-m", "other")
    commits = sorted(["first", "HEAD"], key=lambda ref: ids(project, ref)[0])
    files: dict[str, bytes | None] = {}
    for age, run in enumerate(reversed(runs)):
        files |= as_file(report(project, commits[(newest + age) % 2], f"1{5 - age}:00:00", **run))
    plant(project, files)

    found = local(project, "check")
    assert found.code == code and found.out.startswith("not passed: " if code else "passed: ")
    assert outcomes(found.out) == listed
