"""`ci-esta adoption` names the files a job runs that its hand-written path list misses, on real Git checkouts."""

import subprocess
from pathlib import Path

import pytest

from ci_esta.adoption import inspect
from ci_esta.path_lists import glob_matches
from tests.testing.git_repo import commit, write

WORKFLOW = """\
name: CI
on: [pull_request]
jobs:
  changes:
    runs-on: ubuntu-latest
    outputs:
      types: ${{ steps.filter.outputs.types }}
    steps:
      - id: filter
        uses: dorny/paths-filter@v4
        with:
          filters: |
            types:
%s
  type-check:
    needs: changes
    if: %s
    runs-on: ubuntu-latest
    steps:
      - uses: ./.github/actions/setup
      - run: bash scripts/type-check.sh
"""
ADMITTED = "needs.changes.outputs.types == 'true'"


def suggestions(root: Path) -> dict[str, str]:
    return {item.id: item.advice for item in inspect(root).suggestions}


def repository(root: Path, *globs: str, condition: str = ADMITTED) -> Path:
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    write(root, ".github/workflows/ci.yml", WORKFLOW % ("\n".join(f"              - '{glob}'" for glob in globs), condition))
    write(root, ".github/actions/setup/action.yml",
          "runs:\n  using: composite\n  steps:\n    - run: python tools/install.py\n      shell: bash\n")
    write(root, "scripts/type-check.sh", "pyright src\n")
    write(root, "tools/install.py", "print('install')\n")
    write(root, "src/app.py", "VALUE = 1\n")
    commit(root)
    return root


def test_the_files_a_job_runs_but_its_list_misses_are_named(tmp_path):
    advice = suggestions(repository(tmp_path, "src/**"))["path-list-gap"]
    assert "'type-check'" in advice
    # The script, the local action, and the script that action runs.
    for path in ("scripts/type-check.sh", ".github/actions/setup/action.yml", "tools/install.py"):
        assert path in advice


@pytest.mark.parametrize("globs", [
    ("src/**", "scripts/**", "tools/**", ".github/actions/**"),
    ("{src,scripts,tools}/**", ".github/{workflows,actions}/**"),
    ("**",),
])
def test_a_list_that_covers_those_files_is_not_reported(tmp_path, globs):
    assert "path-list-gap" not in suggestions(repository(tmp_path, *globs))


@pytest.mark.parametrize("condition", [
    # Every pull request runs the job, so the list hides nothing there.
    f"{ADMITTED} || github.event_name == 'pull_request'",
    f"github.event_name == 'pull_request' || {ADMITTED}",
    f"${{{{ {ADMITTED} && false }}}}",
    # The job runs when the list does not match, so a file the list misses runs it.
    "needs.changes.outputs.types != 'true'",
    "needs.changes.outputs.types == 'false'",
    "${{ !needs.changes.outputs.types }}",
    # No path list decides this job.
    "github.event_name == 'pull_request'",
])
def test_a_job_the_list_does_not_decide_is_not_reported(tmp_path, condition):
    assert "path-list-gap" not in suggestions(repository(tmp_path, "src/**", condition=condition))


def test_an_uncommitted_fix_to_the_list_clears_the_finding(tmp_path):
    root = repository(tmp_path, "src/**")
    path = root / ".github/workflows/ci.yml"
    path.write_text(path.read_text().replace("'src/**'", "'**'"))
    assert "path-list-gap" not in suggestions(root)


def test_a_directory_git_does_not_track_says_the_check_did_not_run(tmp_path):
    write(tmp_path, ".github/workflows/ci.yml", WORKFLOW % ("              - 'src/**'", ADMITTED))
    assert any("were not checked" in note for note in inspect(tmp_path).limitations)


@pytest.mark.parametrize(("pattern", "path", "expected"), [
    ("**/*.py", "setup.py", True),
    ("src/{a,b}/**", "src/b/x.py", True),
    ("src/{a,b}/**", "src/c/x.py", False),
    ("!docs/**", "docs/a.md", False),
    ("!docs/**", "src/a.py", True),
])
def test_globs_follow_the_filter_action(pattern, path, expected):
    assert glob_matches(path, pattern) is expected


@pytest.mark.parametrize(("lanes", "reported"), [("'{}'", True), ("'{\"tests\":\"Tests\"}'", False),
                                                 ("${{ steps.pick.outputs.lanes }}", False)])
def test_reuse_with_no_lanes_is_reported(tmp_path, lanes, reported):
    write(tmp_path, ".github/workflows/ci.yml", f"""\
on: [pull_request]
jobs:
  plan:
    steps:
      - uses: gigaverse-app/ci-esta/actions/resolve-lane-evidence@v1
        with:
          lanes: {lanes}
""")
    assert ("reuse-no-lanes" in suggestions(tmp_path)) is reported
