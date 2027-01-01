"""`ci-esta local-tests run --affects`: a claim is kept before the tests run, shown and compared, and decides nothing."""

import json
import os
import platform
import re
import signal
from pathlib import Path

import pytest

from tests.testing.git_repo import commit, git, write
from tests.testing.local_tests_repo import (  # noqa: F401
    BRANCH,
    CLAIMS,
    EVIL,
    IN,
    LOST,
    OUT,
    as_file,
    claim_at,
    claims,
    clock,
    clone,
    command_that,
    encoded,
    failing,
    hook,
    ids,
    interruptible_run,
    isolated_fixture,
    junit_xml,
    local_fixture,
    path_for,
    plant,
    planted_claim,
    project_fixture,
    report,
    report_files,
    runs,
    seed_fixture,
    tip,
    with_remote,
    with_tests,
)
from tests.testing.test_local_tests_branch import printable

# Outside the checkout, so that only a command that ran leaves it.
MARK = "open('../ran', 'w').close()"
CART = ["--affects", "tests/cart", "--why", "w"]
NOTHING, UNSURE = ["--affects-nothing", "--why", "w"], ["--not-sure", "--why", "w"]
LATE = "nothing shows that it was saved before this run"
posix = pytest.mark.skipif(os.name != "posix", reason="POSIX signals, hooks and byte names")


@pytest.fixture(name="repo")
def repo_fixture(project: Path) -> Path:
    return with_tests(project)


def entry(out: str, exit_code: int) -> str:
    """What `check` says about the one run that ended with this code."""
    (found,) = [part for part in out.split("\n- ")[1:] if f"exit code {exit_code};" in part]
    return found


def test_a_claim_is_stored_before_the_tests_and_compared_with_what_failed(repo, tmp_path, local) -> None:
    remote = with_remote(repo)
    _, tree = ids(repo)
    look = f"""
open('../seen', 'wb').write(subprocess.check_output(['git', 'ls-tree', '-r', '--name-only', '{BRANCH}']))
open('../given', 'w', encoding='utf-8').write(ascii([sys.argv[1:], dict(os.environ)]))"""
    ran = local(repo, "run", "--push", "--affects", "tests/cart", "--why", "Only the rounding changed", "--",
                *command_that(1, failing(IN, OUT, LOST), look))
    assert ran.code == 1, ran.err

    (claim,) = claims(repo)
    assert (tmp_path / "seen").read_text().splitlines() == ["README.md", claim]
    assert claim.startswith(f"{CLAIMS}{tree}/")
    assert "rounding" not in (tmp_path / "given").read_text(encoding="utf-8")
    ((path, stored),) = runs(repo).items()
    added = [git(repo, "log", "--format=%H", "--diff-filter=A", BRANCH, "--", name) for name in (claim, path)]
    git(repo, "merge-base", "--is-ancestor", *added)
    assert added[0] != added[1] and stored["claims"] == [claim]

    other = clone(remote, tmp_path / "other")
    found = local(other, "check")
    assert found.code == 1
    for text in (ran.err, found.out):
        assert "claim 1: can affect tests/cart" in text and "why: Only the rounding changed" in text
        assert "1 inside (tests/cart/test_total.py), 1 outside (tests/test_login.py), 1 can't be placed" in text
    assert "A claim is what the author said" in found.out

    git(other, "commit", "-q", "--amend", "-m", "other")
    assert "claim 1: " in local(other, "check").out
    write(other, "app.py", "x = 2\n")
    commit(other)
    found = local(other, "check")
    assert found.out.startswith("no report: ") and "claim" not in found.out


# Stating a claim


def test_the_claim_holds_exactly_the_described_fields(repo, tmp_path, local) -> None:
    command = command_that(junit=junit_xml(passed=2), does=MARK)
    ran = local(repo, "run", "--affects", "tests/cart", "--why", "Only\nthe   rounding", "--", *command,
                now=clock("10:02:05.900000", "10:03:17"))
    assert ran.code == 0 and (tmp_path / "ran").exists(), ran.err

    claim = planted_claim(repo, why="Only the rounding")
    fields = report(repo, command=command, system=f"{platform.system()} {platform.machine()}",
                    tests={"total": 2, "failed": 0, "skipped": 0, "failed_names": [], "passed": 2})
    outcome = fields.pop("outcome")
    expected = encoded(fields | {"claims": list(claim), "outcome": outcome})
    assert report_files(repo) == claim | {path_for(expected, ids(repo)[0]): expected}
    assert f"claim: {ids(repo)[0][:12]}" in git(repo, "log", "--format=%s", BRANCH).splitlines()


@pytest.mark.parametrize("args, affects, said", [
    (NOTHING, [[]], "can affect nothing"), (UNSURE, [None], "not sure what is affected"), ([], [], None),
], ids=["nothing", "not-sure", "no-claim"])
def test_nothing_not_sure_and_no_claim_stay_different(repo, local, args, affects, said) -> None:
    ran = local(repo, "run", *args, "--", *command_that())
    assert ran.code == 0, ran.err
    assert [claim["affects"] for claim in claims(repo).values()] == affects
    for text in (ran.err, local(repo, "check").out):
        assert re.findall("can affect nothing|not sure what is affected", text) == [said] * (said is not None)
        assert said or "claim" not in text


@pytest.mark.parametrize("where, args, affects, case, placed", [
    pytest.param("tests", ["./cart/", "../web", "test_login.py", "--affects", "cart"],
                 ["tests/cart", "tests/test_login.py", "web"], OUT, "1 inside (tests/test_login.py)", id="from-a-subfolder"),
    pytest.param(".", ["."], ["."], {"classname": "tools.tests.test_config", "name": "test_x"},
                 "1 inside (tools/tests/test_config.py)", id="everything"),
    # What `cd tests; pytest ../tools/tests` can write: the folder of the start says nothing about the file.
    pytest.param("tests", ["."], ["tests"], LOST, "0 inside, 0 outside, 1 can't be placed", id="tests-of-another-folder"),
])
def test_paths_are_kept_from_the_top_of_the_repository(repo, local, where, args, affects, case, placed) -> None:
    ran = local(repo / where, "run", "--affects", *args, "--why", "w", "--", *command_that(1, failing(case)))
    assert ran.code == 1 and placed in ran.err, ran.err
    assert [claim["affects"] for claim in claims(repo).values()] == [affects]


@pytest.mark.parametrize("paths", [
    ["tests/nope.py"], [""], ["{repo}/tests"], ["../project/tests"], ["tests/test_login.py::test_t"], ["tests/*.py"],
    ["build"], ["test"], ["tests/cart", "tests/nope.py"],
], ids=str)
def test_a_path_that_is_not_in_the_commit_stops_everything(repo, tmp_path, local, paths) -> None:
    write(repo, "build/old")
    given = [path.format(repo=repo) for path in paths]
    ran = local(repo, "run", "--affects", *given, "--why", "w", "--", *command_that(does=MARK))
    assert ran.code == 125 and "nothing ran: " in ran.err, ran.err
    assert re.split(r"[\\/]", given[-1])[-1] in ran.err
    assert not (tmp_path / "ran").exists() and not tip(repo)


@pytest.mark.parametrize("args, code", [
    (["run", "--affects", "tests"], 2),
    (["run", "--why", "w"], 2),
    (["run", "--affects", "tests", "--not-sure", "--why", "w"], 2),
    (["run", "--affects-nothing", "--not-sure", "--why", "w"], 2),
    (["run", "--affects", "tests", "--affects-nothing", "--why", "w"], 2),
    (["run", "--affects", "tests", "--why", " "], 2),
    (["run", "--affects", "tests", "--why", "w" * 501], 2),
    (["run", "--affects", "tests", "--why", "w" * 500], 0),
], ids=lambda value: " ".join(value)[:60] if isinstance(value, list) else "")
def test_a_claim_is_one_answer_with_a_short_reason(repo, tmp_path, local, args, code) -> None:
    ran = local(repo, *args, "--", *command_that(does=MARK))
    assert ran.code == code, ran.err
    assert (tmp_path / "ran").exists() is (code == 0) is bool(tip(repo))


def test_a_backslash_separates_folders_on_windows_only(repo, local) -> None:
    ran = local(repo, "run", "--affects", r"tests\cart", "--why", "w", "--", *command_that())
    windows = os.name == "nt"
    assert ran.code == (0 if windows else 125), ran.err
    assert [claim["affects"] for claim in claims(repo).values()] == [["tests/cart"]] * windows


def test_the_reason_is_kept_without_secrets_and_shown_safely(repo, tmp_path, local, monkeypatch) -> None:
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(tmp_path / "home/quillwort"))
    monkeypatch.setenv("DEPLOY_SECRET", "hush-hush-1")
    why = f"Rounding, see {tmp_path / 'home/quillwort/x'} hush-hush-1 https://u:hunter2@h/ {EVIL}"
    ran = local(repo, "run", "--affects", "tests", "--why", why, "--", *command_that())
    assert ran.code == 0, ran.err
    (claim,) = claims(repo).values()
    assert claim["why"].startswith("Rounding, see ")

    found = local(repo, "check")
    assert printable(ran) and printable(found)
    stored = git(repo, "log", "--format=raw", "-p", BRANCH)
    for text in (ran.err, found.out):
        assert "Rounding, see " in text and "forged" in text
        assert not re.search("^passed: forged", text, re.MULTILINE)
    for text in (stored, ran.err, found.out):
        assert re.findall("quillwort|hush|hunter2", text) == []


@posix
def test_nothing_runs_when_the_claim_cannot_be_stored(repo, tmp_path, local) -> None:
    hook(repo, "reference-transaction", '[ "$1" != prepared ]')
    ran = local(repo, "run", *CART, "--", *command_that(does=MARK))
    assert ran.code == 125 and "nothing ran: " in ran.err, ran.err
    assert not (tmp_path / "ran").exists() and not tip(repo)


@posix
def test_a_file_name_that_is_not_utf_8_does_not_stop_a_claim(repo, local) -> None:
    try:
        (repo / "tests/cart/a\udcff.py").write_text("")
    except OSError:
        pytest.skip("this file system takes only UTF-8 names")
    commit(repo)
    ran = local(repo, "run", *CART, "--", *command_that(1, failing(IN)))
    assert ran.code == 1 and "1 inside (tests/cart/test_total.py)" in ran.err, ran.err
    assert len(claims(repo)) == len(runs(repo)) == 1


# Before and after a result


def test_a_later_run_on_the_same_files_is_compared_with_the_claim(repo, local) -> None:
    assert local(repo, "run", *CART, "--", *command_that()).code == 0
    ran = local(repo, "run", "--", *command_that(1, failing(IN)))
    assert ran.code == 1 and "claim 1: " in ran.err and "1 inside" in ran.err, ran.err

    (claim,) = claims(repo)
    assert [stored["claims"] for stored in runs(repo).values()] == [[claim]] * 2
    found = local(repo, "check").out
    assert "1 inside (tests/cart/test_total.py)" in entry(found, 1) and "not put to the test" in entry(found, 0)


@pytest.mark.parametrize("claimed", ["10:00:00", "09:00:00"], ids=["same-second", "clock-set-back"])
def test_a_claim_made_after_a_result_never_looks_earlier(repo, local, claimed) -> None:
    local(repo, "run", "--", *command_that(3, failing(IN)), now=clock("10:00:00", "10:00:00"))
    ran = local(repo, "run", *CART, "--", *command_that(4, failing(IN)), now=clock(claimed, claimed))
    assert ran.code == 4, ran.err

    (claim,) = claims(repo).values()
    assert claim["result_known"] is True
    found = local(repo, "check").out
    for text in (ran.err, found):
        assert "already held a result for these files" in text and "held no result" not in text
    assert LATE in entry(found, 3) and "inside" not in entry(found, 3)
    assert "1 inside" in entry(found, 4) and LATE not in entry(found, 4)


def test_claims_stay_as_they_are_and_are_pushed_with_the_reports(repo, local) -> None:
    remote = with_remote(repo)
    first = local(repo, "run", "--push", *CART, "--", *command_that(), now=clock("10:00:00", "10:00:01"))
    assert first.code == 0 and "pushed 1 report and 1 claim to origin" in first.err, first.err
    before = report_files(repo)
    second = ["--affects", "tests/test_login.py", "--why", "x"]
    assert local(repo, "run", *second, "--", *command_that(), now=clock("10:00:02", "10:00:03")).code == 0
    third = local(repo, "run", "--push", "--", *command_that(), now=clock("10:00:04", "10:00:05"))
    assert "pushed 2 reports and 1 claim to origin" in third.err, third.err

    assert before.items() < report_files(repo).items() == report_files(remote).items()
    made = claims(repo)
    assert [claim["result_known"] for claim in made.values()] == [False, True]
    assert [stored["claims"] for stored in runs(repo).values()] == [list(made)[:1], list(made), list(made)]
    found = local(repo, "check").out
    assert found.index("claim 1: can affect tests/cart\n") < found.index("claim 2: can affect tests/test_login.py\n")


@pytest.mark.parametrize("name, fetched", [("origin", True), ("a/b", True), ("origin", False)])
def test_a_result_is_known_when_this_clone_holds_it(repo, tmp_path, local, name, fetched) -> None:
    remote = with_remote(repo)
    other = clone(remote, tmp_path / "other", "-o", name)
    assert local(repo, "run", "--push", "--", *command_that(3)).code == 3
    if fetched:
        assert local(other, "check").code == 1
    ran = local(other, "run", "--push", *CART, "--", *command_that(4))
    assert ran.code == 4, ran.err

    assert [claim["result_known"] for claim in claims(remote).values()] == [fetched]
    found = local(repo, "check").out
    assert ("already held a result" in found) is fetched and LATE in entry(found, 3) and LATE not in entry(found, 4)


@pytest.mark.parametrize("held", [[], CART], ids=["report", "report-and-claim"])
def test_only_a_run_with_a_claim_needs_what_only_the_remote_holds(repo, tmp_path, local, monkeypatch, held) -> None:
    # Git can refuse to fetch a missing file over file:// by itself, which would hide a fetch by the command.
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "file")
    remote = with_remote(repo)
    git(remote, "config", "uploadpack.allowFilter", "true")
    assert local(repo, "run", "--push", *held, "--", *command_that()).code == 0
    partial = clone(remote.as_uri(), tmp_path / "partial", "--filter=blob:none")
    if "?" not in git(partial, "rev-list", "--objects", "--missing=print", f"origin/{BRANCH}"):
        pytest.skip("this Git makes no partial clones")
    ran = local(partial, "run", "--", *command_that(3))
    assert ran.code == 3 and ("cannot be read here" in ran.err if held else "claim" not in ran.err), ran.err
    gone = remote.rename(tmp_path / "gone")
    ran = local(partial, "run", *CART, "--", *command_that(3, does=MARK))
    assert ran.code == 125 and "nothing ran: " in ran.err and not (tmp_path / "ran").exists(), ran.err
    ran = local(partial, "run", "--", *command_that(3, does=MARK))
    assert ran.code == 3 and (tmp_path / "ran").exists(), ran.err
    assert "cannot be read here" in ran.err if held else "claim" not in ran.err
    # Nothing was fetched while the remote was there, though Git would have done so.
    gone.rename(remote)
    missing = git(partial, "rev-list", "--objects", "--missing=print", f"origin/{BRANCH}").splitlines()
    for path, content in report_files(remote).items():
        blob = git(remote, "rev-parse", f"{BRANCH}:{path}")
        assert f"?{blob}" in missing and git(partial, "cat-file", "blob", blob) == content.decode().strip()


@posix
def test_an_interrupted_run_leaves_its_claim(repo, local) -> None:
    ctrl_c = command_that(does=f"os.killpg(0, {int(signal.SIGINT)})")
    process = interruptible_run(repo, *CART, "--", *ctrl_c)
    errors = process.communicate(timeout=60)[1]
    assert process.returncode == 130, errors
    assert len(claims(repo)) == 1 and not runs(repo)
    found = local(repo, "check")
    assert found.code == 3 and found.out.startswith("no report: ") and "claim 1: " in found.out


# Comparing


@pytest.mark.parametrize("command, code, verdict", [
    pytest.param(command_that(), 0, 0, id="passes"),
    pytest.param(command_that(7, failing(IN)), 7, 1, id="fails"),
    pytest.param(command_that(0, failing(IN)), 125, 1, id="failed-test-but-code-0"),
])
def test_no_claim_changes_a_result(repo, local, command, code, verdict) -> None:
    for number, claim in enumerate(([], ["--affects", "web", "--why", "w"], UNSURE)):
        ran, found = local(repo, "run", *claim, "--", *command), local(repo, "check")
        assert (ran.code, found.code) == (code, verdict), ran.err
        assert found.out.startswith("not passed: " if verdict else "passed: ")
        assert len(claims(repo)) == number
    assert {stored["outcome"] for stored in runs(repo).values()} == {"failed" if verdict else "passed"}


@pytest.mark.parametrize("claim, command, said", [
    pytest.param(CART, command_that(junit=junit_xml(passed=2)), "not put to the test", id="passed"),
    pytest.param(CART, command_that(junit=junit_xml(skipped=2)), "not put to the test", id="skipped"),
    pytest.param(CART, command_that(7), "which tests failed is not known", id="no-junit"),
    pytest.param(CART, command_that(7, junit_xml(passed=2)), "which tests failed is not known", id="no-failure-in-junit"),
    pytest.param(UNSURE, command_that(1, failing(IN)), "the author was not sure", id="not-sure"),
    pytest.param(NOTHING, command_that(1, failing(IN, LOST)),
                 "0 inside, 1 outside (tests/cart/test_total.py), 1 can't be placed", id="nothing"),
])
def test_what_is_said_follows_from_the_claim_and_the_result(repo, local, claim, command, said) -> None:
    ran = local(repo, "run", *claim, "--", *command)
    phrases = "not put to the test|which tests failed is not known|the author was not sure|[0-9]+ inside.*"
    for text in (ran.err, local(repo, "check").out):
        assert re.findall(phrases, text) == [said], text
        assert not re.search(r"\b(right|correct|confirmed|wrong)\b", text)


def test_every_failure_is_compared_beyond_the_names_that_are_kept(project, local) -> None:
    many = [f"tests/many/test_{number}.py" for number in range(30)]
    repo = with_tests(project, *many)
    cases = [{"classname": path[:-3].replace("/", "."), "name": "test_t"} for path in many]
    ran = local(repo, "run", *CART, "--", *command_that(1, failing(*cases, IN)))

    (stored,) = runs(repo).values()
    assert len(stored["tests"]["failed_names"]) == 20
    assert stored["tests"]["failed_files"] == dict.fromkeys([*many, "tests/cart/test_total.py"], 1)
    for text in (ran.err, local(repo, "check").out):
        assert "1 inside (tests/cart/test_total.py), 30 outside (" in text and "and 25 more" in text


# Foreign and older files


def test_the_start_of_a_name_is_not_a_folder_that_holds_it(repo, local) -> None:
    plant(repo, planted_claim(repo, affects=["tests/ca"]))
    ran = local(repo, "run", "--", *command_that(1, failing(IN)))
    assert "0 inside, 1 outside (tests/cart/test_total.py), 0 can't be placed" in ran.err, ran.err


def test_a_reason_that_names_another_tree_does_not_bring_the_claim_there(repo, local) -> None:
    elsewhere = claim_at("a" * 40, *planted_claim(repo, why=ids(repo)[1]).values())
    plant(repo, elsewhere | planted_claim(repo))
    found = local(repo, "check").out
    assert "claim 1: " in found and "claim 2" not in found and "not counted: " not in found


OLD_COUNTS = {"total": 2, "failed": 2, "skipped": 0, "failed_names": ["t::a", "t::b"], "passed": 0}


@pytest.mark.parametrize("listed, said", [(False, LATE), (True, "0 inside, 0 outside, 2 can't be placed")])
def test_a_report_without_files_of_failed_tests_places_none(repo, local, listed, said) -> None:
    claim = planted_claim(repo)
    new = {"claims": list(claim)} if listed else {}
    plant(repo, claim | as_file(report(repo, exit_code=1, tests=OLD_COUNTS, outcome="failed", **new)))
    found = local(repo, "check")
    assert found.code == 1 and "2 tests: 0 passed, 2 failed, 0 skipped" in found.out
    assert said in entry(found.out, 1) and "not counted: " not in found.out


def edited(repo: Path) -> dict[str, bytes]:
    return dict(zip(planted_claim(repo), planted_claim(repo, why="other").values()))


def without_affects(repo: Path) -> dict[str, bytes]:
    fields = json.loads(*planted_claim(repo).values())
    del fields["affects"]
    return claim_at(ids(repo)[1], encoded(fields))


@pytest.mark.parametrize("files", [
    pytest.param(lambda repo: claim_at(ids(repo)[1], b"not JSON"), id="not-json"),
    pytest.param(lambda repo: planted_claim(repo, schema_version="ci-esta/local-tests-claim/v2"), id="other-version"),
    pytest.param(lambda repo: planted_claim(repo, affects="x"), id="affects-is-text"),
    pytest.param(without_affects, id="no-affects"),
    pytest.param(lambda repo: planted_claim(repo, made_at="2026-12-31T10:02:05"), id="time-without-zone"),
    pytest.param(lambda repo: planted_claim(repo, made_at="0001-01-01T00:00:00+23:00"), id="time-before-the-calendar"),
    pytest.param(edited, id="edited-by-hand"),
])
def test_a_file_that_does_not_read_as_a_claim_is_named_and_changes_nothing(repo, local, files) -> None:
    plant(repo, as_file(report(repo)))
    before = local(repo, "check").out.splitlines()
    plant(repo, files(repo))
    found = local(repo, "check")
    assert found.code == 0 and "not counted: " in found.out and "claim 1" not in found.out
    assert [line for line in found.out.splitlines() if line in before] == before


def counts(files: dict[str, int]) -> dict[str, object]:
    return {"exit_code": 1, "outcome": "failed", "tests": OLD_COUNTS | {"failed_files": files}}


@pytest.mark.parametrize("files", [{"tests/a.py": 3}, {"tests/a.py": 2, "tests/b.py": 1}, {"tests/a.py": 0}], ids=str)
def test_a_report_whose_files_do_not_fit_its_failures_never_counts(repo, local, files) -> None:
    plant(repo, planted_claim(repo) | as_file(report(repo, **counts(files))))
    found = local(repo, "check").out
    assert "not counted: " in found and "\n- " not in found and "claim 1: " in found


def test_hostile_text_in_a_claim_and_in_file_names_is_shown_safely(repo, local) -> None:
    long = [f"tests/{number}" + "p" * 5000 for number in range(30)]
    claim = planted_claim(repo, affects=[EVIL, *long], why=EVIL + "y" * 9000)
    fields = report(repo, claims=list(claim), **counts({EVIL: 1, "f" * 5000: 1}))
    plant(repo, claim | as_file(fields))
    ran, found = local(repo, "run", "--", *command_that()), local(repo, "check")
    assert found.out.count("forged") >= 3 and "1 inside" in entry(found.out, 1) and "not counted: " not in found.out
    assert printable(ran) and printable(found) and "can affect" in ran.err
    for text in (ran.err, found.out):
        assert max(map(len, text.splitlines())) < 1000 and not re.search("^passed: forged", text, re.MULTILINE)


def test_the_released_reader_still_understands_the_branch(repo, local) -> None:
    """It writes only below `reports`, searches the files for the tree, and leaves out fields it does not know."""
    command = command_that(1, failing(IN, OUT))
    for claim in (CART, NOTHING):
        local(repo, "run", *claim, "--", *command, now=clock("10:02:05", "10:03:17"))
    assert git(repo, "ls-tree", "--name-only", BRANCH).splitlines() == ["README.md", "reports"]
    found = git(repo, "grep", "-l", "-F", ids(repo)[1], BRANCH, "--", "reports").splitlines()
    assert found == [f"{BRANCH}:{path}" for path in runs(repo)] and len(found) == len(claims(repo)) == 2

    names = [f"{case['classname']}::{case['name']}" for case in (IN, OUT)]
    expected = report(repo, command=command, system=f"{platform.system()} {platform.machine()}", exit_code=1,
                      outcome="failed", tests=OLD_COUNTS | {"failed_names": names})
    for path, stored in runs(repo).items():
        assert re.fullmatch(r"reports/([0-9a-f]{40}|[0-9a-f]{64})/\d{8}T\d{6}Z-[0-9a-f]{12}\.json", path)
        assert stored.pop("claims") and stored["tests"].pop("failed_files")
        assert stored == expected
