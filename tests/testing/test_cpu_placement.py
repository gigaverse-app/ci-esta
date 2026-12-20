"""Shards on a shared node must not all land on its lowest-numbered CPUs."""

import json
import os
import random
import sys
from pathlib import Path

import pytest

from ci_esta.testing import cpu_placement
from ci_esta.testing.cli import main
from ci_esta.testing.cpu_placement import busy_fractions, place_shards, read_cores, read_cpu_times
from ci_esta.testing.local_shards import LocalShardRunConfig, run_local_shards


def test_a_second_runner_on_the_node_takes_the_cpus_the_first_left_idle():
    """
    INVARIANT: with spare CPUs, no shard is placed on a CPU another process is using.

    This is the measured failure: two 16-shard runners on one 32-CPU node both pinned to CPUs 0-15.
    """
    busy = {cpu: 0.97 for cpu in range(16)} | {cpu: 0.01 for cpu in range(16, 32)}
    placed = place_shards(list(range(1, 17)), list(range(32)), busy)
    assert sorted(placed.values()) == list(range(16, 32))
    assert sorted(placed) == list(range(1, 17))


def test_every_shard_gets_a_distinct_cpu_and_the_least_busy_fill_the_gap():
    busy = {0: 0.9, 1: 0.6, 2: 0.0, 3: 0.4, 4: 0.0, 5: 0.8}
    placed = place_shards([1, 2, 3, 4], range(6), busy)
    assert len(set(placed.values())) == 4
    # Two idle CPUs, then the two least busy of the rest.
    assert sorted(placed.values()) == [1, 2, 3, 4]


def test_two_runners_that_start_together_do_not_both_choose_the_lowest_cpus():
    """Both see an idle node. Deterministic choice would collide on every CPU; random choice must not."""
    idle = {cpu: 0.0 for cpu in range(32)}
    first = place_shards(range(1, 17), range(32), idle, rng=random.Random(1))
    second = place_shards(range(1, 17), range(32), idle, rng=random.Random(2))
    assert sorted(first.values()) != list(range(16)) or sorted(second.values()) != list(range(16))
    assert len(set(first.values()) & set(second.values())) < 16


@pytest.mark.parametrize("allowed", [[0, 1, 2, 3], [4, 5]])
def test_without_spare_cpus_shards_wrap_over_the_allowed_set_in_order(allowed):
    """A runner that owns its CPUs keeps the stable mapping callers used before."""
    placed = place_shards([1, 2, 3, 4], allowed, {})
    assert [placed[shard] for shard in (1, 2, 3, 4)] == [allowed[index % len(allowed)] for index in range(4)]


def test_unmeasurable_or_empty_inputs_place_nothing_or_fall_back():
    assert place_shards([1, 2], [], {}) == {}
    assert place_shards([], [0, 1], {}) == {}
    # No measurement at all still spreads over the allowed CPUs rather than failing.
    assert len(set(place_shards([1, 2], range(8), {}).values())) == 2


def test_busy_share_comes_from_two_readings_of_the_kernel_counters(tmp_path: Path):
    stat = tmp_path / "stat"
    stat.write_text("cpu  10 0 10 80 0 0 0 0 0 0\ncpu0 100 0 0 100 0 0 0 0 0 0\ncpu1 0 0 0 200 0 0 0 0 0 0\nintr 1\n")
    before = read_cpu_times(stat)
    assert before == {0: (100, 200), 1: (0, 200)}
    stat.write_text("cpu0 190 0 0 110 0 0 0 0 0 0\ncpu1 0 0 0 300 0 0 0 0 0 0\n")
    readings = iter([before, read_cpu_times(stat)])
    fractions = busy_fractions(read=lambda: next(readings), sleep=lambda _seconds: None)
    assert fractions == {0: 0.9, 1: 0.0}
    assert busy_fractions(read=dict, sleep=lambda _seconds: None) == {}
    assert read_cpu_times(tmp_path / "missing") == {}


def test_each_shard_process_is_told_its_cpu_where_the_platform_supports_it(tmp_path: Path):
    """The runner only advises: the shard command decides whether to pin itself."""
    worker = tmp_path / "worker.py"
    worker.write_text(
        "import os, pathlib\n"
        "pathlib.Path(os.environ['OUT']).joinpath(os.environ['GV_PYTEST_SHARD_INDEX'])"
        ".write_text(os.environ.get('CI_ESTA_SHARD_CPU', ''))\n"
    )
    config = LocalShardRunConfig(shard_count=3, command=[sys.executable, str(worker)], log_dir=tmp_path / "logs",
                                 adaptive_cpus=False, environment={"OUT": str(tmp_path)})
    assert run_local_shards(config) == 0
    told = [(tmp_path / str(shard)).read_text() for shard in (1, 2, 3)]
    if not hasattr(os, "sched_getaffinity"):
        assert told == ["", "", ""]
        return
    allowed = os.sched_getaffinity(0)
    assert all(int(cpu) in allowed for cpu in told)
    assert len(set(told)) == min(3, len(allowed))


HYPERTHREADED = {cpu: cpu % 16 for cpu in range(32)}  # CPU n and n+16 share core n, as on Intel nodes


@pytest.mark.parametrize("seed", range(5))
def test_a_runner_alone_on_a_hyperthreaded_node_gives_every_shard_its_own_core(seed):
    """
    INVARIANT: no two shards share a physical core while a free core remains.

    Choosing idle CPUs without regard to cores put pairs of shards on sibling hyperthreads. Full
    runs alone on a 32-CPU node went from a 161 s mean shard to 185-228 s.
    """
    placed = place_shards(range(1, 17), range(32), {}, cores=HYPERTHREADED, rng=random.Random(seed))
    assert len({HYPERTHREADED[cpu] for cpu in placed.values()}) == 16


def test_next_to_a_neighbour_shards_take_the_idle_thread_of_each_core():
    """A neighbour holds one thread of every core: the other thread is the best that is left."""
    busy = {cpu: 0.97 for cpu in range(16)} | {cpu: 0.0 for cpu in range(16, 32)}
    placed = place_shards(range(1, 17), range(32), busy, cores=HYPERTHREADED)
    assert sorted(placed.values()) == list(range(16, 32))


def test_whole_idle_cores_are_used_before_the_free_thread_of_a_busy_core():
    cores = {0: 0, 4: 0, 1: 1, 5: 1, 2: 2, 6: 2, 3: 3, 7: 3}
    busy = {0: 0.9, 4: 0.0, 1: 0.0, 5: 0.0, 2: 0.0, 6: 0.0, 3: 0.0, 7: 0.0}
    placed = place_shards([1, 2, 3], range(8), busy, cores=cores)
    assert {cores[cpu] for cpu in placed.values()} == {1, 2, 3}


def test_core_topology_is_read_from_sibling_lists_and_defaults_to_one_core_per_cpu(tmp_path: Path):
    for cpu, siblings in {0: "0,2", 2: "0,2", 1: "1-3"}.items():
        topology = tmp_path / f"cpu{cpu}" / "topology"
        topology.mkdir(parents=True)
        (topology / "thread_siblings_list").write_text(siblings + "\n")
    assert read_cores([0, 1, 2, 5], tmp_path) == {0: 0, 1: 1, 2: 0, 5: 5}


@pytest.mark.parametrize(
    "budget, expected",
    [(8, [1, 2, 1, 2, 2]), (6, [1, 1, 1, 2, 1]), (5, [1] * 5), (32, [1, 2, 2, 2, 2])],
)
def test_spares_follow_local_timings_within_affinity_and_budget(monkeypatch, budget, expected):
    allowed = list(range(2, 22, 2))
    monkeypatch.setattr(cpu_placement, "allowed_cpus", lambda: allowed)
    monkeypatch.setattr(cpu_placement, "busy_fractions", lambda: {c: float(c == 20) for c in allowed})
    monkeypatch.setattr(cpu_placement, "read_cores", lambda cpus: {c: c for c in cpus})
    monkeypatch.setattr(cpu_placement, "cpu_quota", lambda: None)
    masks = cpu_placement.plan_shard_cpus(range(2, 7), cpu_budget=budget, weights=[999, 0, 8, 4, 10, 8])
    assigned = [str(masks[i]).split(",") for i in range(2, 7)]
    assert list(map(len, assigned)) == expected
    cpus = [int(cpu) for mask in assigned for cpu in mask]
    assert len(set(cpus)) == len(cpus)
    assert set(cpus) <= set(allowed) - {20}


RECORD_ASSIGNED_CPUS = ("import os, pathlib; pathlib.Path(os.environ['GV_PYTEST_SHARD_INDEX'])"
                        ".write_text(os.environ['CI_ESTA_SHARD_CPU'])")


def test_cli_gives_only_measured_parallel_work_a_second_cpu(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cpu_placement, "allowed_cpus", lambda: [1, 3, 5, 7, 9, 11])
    monkeypatch.setattr(cpu_placement, "busy_fractions", lambda: dict.fromkeys(range(12), 0.0))
    monkeypatch.setattr(cpu_placement, "cpu_quota", lambda: None)
    Path("tests").mkdir()
    for name in ("slow", "parallel", "new"):
        Path(f"tests/test_{name}.py").touch()
    Path(".test_durations").write_text(json.dumps({"tests/test_slow.py": 30, "tests/test_parallel.py::test_a": 10}))
    plan = ["plan", "--shards", "3", "--output-dir", "splits", "--exact-files"]
    assert main(plan + ["--cpu-plan", "splits/cpu.json", "--parallel-path", "tests/test_parallel.py",
                        "--parallel-path", "tests/test_new.py"]) == 0
    assert json.loads(Path("splits/cpu.json").read_text()) == [0, 10, 0]
    assert main(["run-local", "--shards", "3", "--log-dir", "logs", "--cpu-budget", "6",
                 "--cpu-plan", "splits/cpu.json", "--", sys.executable, "-c", RECORD_ASSIGNED_CPUS]) == 0
    assert [len(Path(str(i)).read_text().split(",")) for i in range(1, 4)] == [1, 2, 1]


@pytest.mark.parametrize("data", [None, "broken", "[1]", "[1, -2]", "[1, NaN]", "[1, true]"])
def test_invalid_or_missing_weights_preserve_default_affinity(tmp_path, data):
    plan = tmp_path / "weights.json"
    if data is not None:
        plan.write_text(data)
    config = LocalShardRunConfig(shard_count=2, command=["pytest"], log_dir=tmp_path, cpu_budget=4, cpu_plan=plan)
    assert config.cpu_weights() == []


def test_no_idle_sample_or_spare_cpu_keeps_single_pins(monkeypatch):
    monkeypatch.setattr(cpu_placement, "busy_fractions", lambda: {})
    for allowed in ([], [1], [1, 2], [1, 2, 3]):
        monkeypatch.setattr(cpu_placement, "allowed_cpus", lambda: allowed)
        masks = cpu_placement.plan_shard_cpus([1, 2], cpu_budget=4, weights=[1, 2])
        assert len(masks) == (2 if allowed else 0)
        assert all(isinstance(mask, int) for mask in masks)

@pytest.mark.parametrize(
    "flags,quota,widths",
    [
        ([], None, [2, 2, 2, 1, 1]),
        ([], 6, [2, 1, 1, 1, 1]),
        (["--cpu-budget", "7"], None, [2, 2, 1, 1, 1]),
        (["--cpu-budget", "8"], 5, [1] * 5),
        (["--no-adaptive-cpus"], None, [1] * 5),
    ],
)
def test_default_handoff_to_local_pool(tmp_path, monkeypatch, flags, quota, widths):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cpu_placement, "allowed_cpus", lambda: list(range(8)))
    monkeypatch.setattr(cpu_placement, "busy_fractions", lambda: dict.fromkeys(range(8), 0.0))
    monkeypatch.setattr(cpu_placement, "cpu_quota", lambda: quota)
    Path("tests").mkdir()
    history = {f"tests/test_{i}.py": 20 - i for i in range(6)}
    for path in history:
        Path(path).touch()
    Path(".test_durations").write_text(json.dumps(history))
    assert main(["plan", "--shards", "6", "--output-dir", "splits", "--exact-files"]) == 0
    # Exercise a runner that owns only the last five global shards.
    assert json.loads(Path("splits/ci-esta-cpu.json").read_text()) == list(history.values())
    assert main(["run-local", "--shards", "6", "--first-shard", "2", "--log-dir", "logs",
                 *flags, "--", sys.executable, "-c", RECORD_ASSIGNED_CPUS]) == 0
    assert [len(Path(str(i)).read_text().split(",")) for i in range(2, 7)] == widths

def test_cpu_quota_uses_tightest_visible_group_and_rounds_down(tmp_path):
    membership = tmp_path / "membership"
    membership.write_text("0::/pool/worker")
    worker = tmp_path / "pool/worker"
    worker.mkdir(parents=True)
    (tmp_path / "cpu.max").write_text("max 100000")
    assert cpu_placement.cpu_quota(tmp_path, membership) is None
    (worker / "cpu.max").write_text("800000 100000")
    (worker.parent / "cpu.max").write_text("650000 100000")
    assert cpu_placement.cpu_quota(tmp_path, membership) == 6


def test_legacy_cpu_quota(tmp_path):
    controller = tmp_path / "cpu"
    controller.mkdir()
    (controller / "cpu.cfs_quota_us").write_text("350000")
    (controller / "cpu.cfs_period_us").write_text("100000")
    assert cpu_placement.cpu_quota(tmp_path, tmp_path / "missing") == 3


def test_unranked_shards_start_at_equal_priority(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = LocalShardRunConfig(shard_count=2, command=["pytest"], log_dir=tmp_path)
    assert config.cpu_weights() == [1, 1]
