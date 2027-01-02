"""Public retention journeys, including independent concurrent writers."""

import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from itertools import permutations

import pytest

from ci_esta.testing.cli import main
from ci_esta.testing.report_dialects import DIALECTS
from ci_esta.testing.timing_history import Observation
from ci_esta.testing.timing_store import (
    TimingHistory,
    combine_histories,
    learn_with_history,
    observation_stamp,
    tracked_python_files,
    tracked_test_files,
)


def report(root, name, seconds):
    (root / name).write_text("def test_ok(): pass\n")
    path = root / f"{name}.xml"
    path.write_text(f'<testsuite><testcase file="{name}" time="{seconds}"/></testsuite>')
    return path


def learn(root, name, seconds, day, history="history.json"):
    path = report(root, name, seconds)
    inventory = root / f"inventory-{name}"
    inventory.write_text("test_a.py\ntest_b.py\n")
    return main([
        "learn", str(path), "--history", str(root / history), "--history-key", "unit",
        "--complete-files", "--tracked-files", str(inventory),
        "--observed-at", f"2026-10-{day:02d}T00:00:00Z", "--working-directory", str(root),
        "--output", str(root / f"costs-{name}.json"),
    ])


def test_partial_and_stale_updates_through_cli(tmp_path):
    learn(tmp_path, "test_a.py", 10, 20)
    learn(tmp_path, "test_b.py", 20, 21)
    learn(tmp_path, "test_a.py", 99, 19)
    assert json.loads((tmp_path / "costs-test_a.py.json").read_text()) == {"test_a.py": 10, "test_b.py": 20}


def test_partial_file_requires_explicit_contract(tmp_path):
    path = report(tmp_path, "test_a.py", 10)
    with pytest.raises(SystemExit):
        main(["learn", str(path), "--history", str(tmp_path / "history.json"), "--history-key", "unit"])
    assert not (tmp_path / "history.json").exists()


def test_concurrent_local_writers_preserve_both_updates(tmp_path):
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(learn, tmp_path, name, seconds, day)
                   for name, seconds, day in [("test_a.py", 10, 20), ("test_b.py", 20, 21)]]
        assert [result.result() for result in results] == [0, 0]
    state = TimingHistory.model_validate_json((tmp_path / "history.json").read_text())
    assert {key: value.seconds for key, value in state.observations.items()} == {"test_a.py": 10, "test_b.py": 20}


def test_concurrent_remote_snapshots_merge_in_either_order(tmp_path):
    # Both runners started without seeing the other's state. Neither publication
    # may overwrite the other; the next reader reconciles both immutable artifacts.
    learn(tmp_path, "test_a.py", 10, 20, "runner-a.json")
    learn(tmp_path, "test_b.py", 20, 21, "runner-b.json")
    states = [TimingHistory.model_validate_json((tmp_path / file).read_text())
              for file in ["runner-a.json", "runner-b.json"]]
    now = datetime(2026, 10, 22, tzinfo=timezone.utc)
    forward = combine_histories(states, "unit", now)
    reverse = combine_histories(states[::-1], "unit", now)
    assert forward == reverse
    assert {key: value.seconds for key, value in forward.observations.items()} == {"test_a.py": 10, "test_b.py": 20}


def test_stamps_normalize_timezones():
    assert observation_stamp(datetime.fromisoformat("2026-10-20T03:00:00+03:00")) == observation_stamp(
        datetime.fromisoformat("2026-10-20T00:00:00+00:00")
    )


def test_expired_deletion_survives_late_checkpoint_and_restoration():
    removed_at = datetime(2026, 10, 1, tzinfo=timezone.utc)
    old = TimingHistory(
        key="unit", observations={"test_a.py": Observation(10, observation_stamp(removed_at))},
        tracked_files={"test_a.py"}, inventory_at=removed_at, inventory_stamp=observation_stamp(removed_at),
    )
    deletion = TimingHistory(
        key="unit", observations={}, tracked_files=set(), removed_files={"test_a.py": removed_at},
        inventory_at=removed_at, inventory_stamp=observation_stamp(removed_at, 1),
    )
    expired = combine_histories([deletion, old], "unit", removed_at.replace(day=16))
    assert expired.observations == {}
    assert expired.removed_files == {"test_a.py": removed_at}
    assert combine_histories([expired, old], "unit", removed_at.replace(day=20)).observations == {}
    restored = old.model_copy(deep=True)
    restored.inventory_at = removed_at.replace(day=21)
    restored.inventory_stamp = observation_stamp(restored.inventory_at)
    restored.observations["test_a.py"] = Observation(20, restored.inventory_stamp)
    result = combine_histories([restored, expired, old], "unit", removed_at.replace(day=22))
    assert result.observations["test_a.py"].seconds == 20
    assert result.removed_files == {}


def test_unmeasured_restoration_resets_grace_for_a_later_deletion():
    first_removal = datetime(2026, 10, 1, tzinfo=timezone.utc)
    expired = TimingHistory(
        key="unit", removed_files={"test_a.py": first_removal},
        inventory_at=first_removal, inventory_stamp=observation_stamp(first_removal),
    )
    # A partial run notices the restored file in Git but never measures it.
    restored = expired.model_copy(deep=True)
    restored.tracked_files = {"test_a.py"}
    restored.inventory_at = first_removal.replace(day=17)
    restored.inventory_stamp = observation_stamp(restored.inventory_at)
    restored = combine_histories([restored, expired], "unit", restored.inventory_at)
    assert restored.observations == {}
    assert restored.removed_files == {}

    removed_again = TimingHistory.model_validate_json(restored.model_dump_json())
    removed_again.tracked_files = set()
    removed_again.inventory_at = first_removal.replace(day=19)
    removed_again.inventory_stamp = observation_stamp(removed_again.inventory_at)
    delayed = restored.model_copy(deep=True)
    delayed.observations = {"test_a.py": Observation(42, observation_stamp(first_removal.replace(day=18)))}
    result = combine_histories([removed_again, delayed, expired], "unit", first_removal.replace(day=20))
    assert result.observations["test_a.py"].seconds == 42
    assert result.removed_files == {"test_a.py": removed_again.inventory_at}


def test_independent_newer_inventory_preserves_expired_deletion_through_cli(tmp_path):
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=30)
    removed_at = start + timedelta(days=1)
    independent_at = now - timedelta(days=1)
    old = TimingHistory(
        key="unit", tracked_files={"test_a.py"},
        observations={"test_a.py": Observation(42, observation_stamp(start))},
        inventory_at=start, inventory_stamp=observation_stamp(start),
    )
    deletion = TimingHistory(
        key="unit", removed_files={"test_a.py": removed_at},
        inventory_at=removed_at, inventory_stamp=observation_stamp(removed_at),
    )
    independent = TimingHistory(
        key="unit", tracked_files={"test_b.py"},
        observations={"test_b.py": Observation(7, observation_stamp(independent_at))},
        inventory_at=independent_at, inventory_stamp=observation_stamp(independent_at),
    )
    snapshots = []
    for index, state in enumerate([old, deletion, independent]):
        path = tmp_path / f"snapshot-{index}.json"
        path.write_text(state.model_dump_json())
        snapshots.append(str(path))
    for order in permutations(snapshots):
        output = tmp_path / "durations.json"
        assert main(["history", *order, "--history-key", "unit", "--output", str(output)]) == 0
        assert json.loads(output.read_text()) == {"test_b.py": 7}
    # Compaction must preserve the tombstone even before the old writer arrives.
    compacted = combine_histories([deletion, independent], "unit", now)
    assert compacted.removed_files == deletion.removed_files
    assert combine_histories([compacted, old], "unit", now).observations == independent.observations


@pytest.mark.parametrize("invalid", ["broken", '{"version":2,"key":"unit"}'])
def test_invalid_history_preserves_history_and_output(tmp_path, invalid):
    (tmp_path / "history.json").write_text(invalid)
    output = tmp_path / "costs-test_a.py.json"
    output.write_text('{"test_a.py":42}')
    with pytest.raises(SystemExit):
        learn(tmp_path, "test_a.py", 10, 20)
    assert (tmp_path / "history.json").read_text() == invalid
    assert output.read_text() == '{"test_a.py":42}'


def test_tracked_python_inventory_does_not_depend_on_literal_pathspecs(tmp_path, monkeypatch):
    """With GIT_LITERAL_PATHSPECS=1, `git ls-files -- '*.py'` looks for a file named `*.py` and finds none."""
    (tmp_path / "tests").mkdir()
    for name in ("tests/test_a.py", "conftest.py", "README.md"):
        (tmp_path / name).write_text("", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    monkeypatch.setenv("GIT_LITERAL_PATHSPECS", "1")
    assert tracked_python_files(tmp_path) == {"tests/test_a.py", "conftest.py"}


def test_tracked_test_files_uses_dialect_pathspecs_and_learns_bun_history(tmp_path, monkeypatch):
    (tmp_path / "src").mkdir()
    for name in ("src/a.test.ts", "src/b.test.tsx", "tests/test_py.py", "README.md"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    monkeypatch.setenv("GIT_LITERAL_PATHSPECS", "1")

    assert tracked_test_files(tmp_path, DIALECTS["bun"]) == {"src/a.test.ts", "src/b.test.tsx"}

    bun_report = tmp_path / "bun.xml"
    bun_report.write_text(
        '<testsuites name="bun test" tests="2" failures="0">'
        '<testsuite name="src/a.test.ts" file="src/a.test.ts" tests="2" failures="0">'
        '<testcase name="one" classname="suite" time="0.25" file="src/a.test.ts"/>'
        '<testcase name="two" classname="suite" time="0.75" file="src/a.test.ts"/>'
        "</testsuite></testsuites>",
        encoding="utf-8",
    )
    output = tmp_path / "bun-durations.json"
    history = tmp_path / "bun-history.json"
    learned = learn_with_history(
        [bun_report],
        history=history,
        key="bun-unit",
        output=output,
        complete_files=True,
        observed_at=datetime(2026, 10, 20, tzinfo=timezone.utc),
        working_directory=tmp_path,
        dialect=DIALECTS["bun"],
    )
    assert learned.durations == {"src/a.test.ts": pytest.approx(1.0)}
    assert json.loads(output.read_text()) == {"src/a.test.ts": pytest.approx(1.0)}
    state = TimingHistory.model_validate_json(history.read_text())
    assert state.dialect == "bun"
    assert state.tracked_files == {"src/a.test.ts", "src/b.test.tsx"}

    py_state = TimingHistory(key="bun-unit", dialect="pytest")
    with pytest.raises(ValueError, match="history dialect mismatch"):
        combine_histories([state, py_state], "bun-unit", datetime(2026, 10, 21, tzinfo=timezone.utc))
