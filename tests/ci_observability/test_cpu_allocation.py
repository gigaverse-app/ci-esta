from datetime import UTC, datetime

import pytest

from ci_esta.ci_observability import allocation
from ci_esta.ci_observability.models import GitHubJobV1, RunnerCpuAllocation, RunnerSkuRateV1
from ci_esta.ci_observability.providers.base import ResourceSample
from ci_esta.ci_observability.report import _observe_job


@pytest.mark.parametrize(("labels", "private", "expected"), [
    (["ubuntu-latest"], True, 2), (["ubuntu-latest"], False, 4),
    (["ubuntu-latest"], None, None), (["ubuntu-slim"], None, 1),
    (["self-hosted", "ubuntu-latest"], True, None), (["custom"], None, 6),
    (["ubuntu-26.04"], True, 2), (["ubuntu-26.04"], False, 4),
    (["ubuntu-26.04-arm"], True, 2), (["ubuntu-26.04-arm"], False, 4),
    (["windows-2025-vs2026"], True, 2), (["windows-2025-vs2026"], False, 4),
    (["windows-11-vs2026-arm"], True, 2), (["windows-11-vs2026-arm"], False, 4),
    (["xcode-27"], True, None), (["xcode-27"], False, None),
    (["macos-26-intel"], True, None), (["macos-26-intel"], False, None),
])
def test_reservations_without_cpu_samples(labels, private, expected):
    start, end = [datetime.fromtimestamp(t, UTC) for t in (100, 115)]
    job = _observe_job(GitHubJobV1(id=2, name="build", labels=labels, runner_name="runner", status="completed",
                                   started_at=start, completed_at=end), start, end)
    rate = RunnerSkuRateV1(sku="custom", runner_label="custom", allocated_cores=6)
    row, = allocation.collect([job], [rate], None, "runners", repository_private=private)
    if expected is None:
        assert row.cpu_allocation is None
    else:
        assert row.cpu_allocation.allocated_core_seconds == expected * 15
        assert row.cpu_allocation.unused_core_seconds is None
        assert row.cpu_allocation.used_core_seconds is None


def test_accounting_clips_scrapes_and_keeps_bursts_above_reservation():
    a = RunnerCpuAllocation(pool="light", cores=2, occupied_seconds=20)
    allocation.measure(allocation.CounterSeries(values=[(5, 0), (15, 30), (25, 60), (35, 90)]), 10, 30, a)
    assert (a.covered_seconds, a.used_core_seconds, a.unused_core_seconds, a.peak_sampled_cores) == (20, 60, -20, 3)


def test_unobserved_edges_resets_and_scrape_outages_cannot_be_counted_as_idle():
    a = RunnerCpuAllocation(pool="light", cores=2, occupied_seconds=150)
    allocation.measure(allocation.CounterSeries(values=[(10, 20), (20, 25), (30, 1), (130, 10)]), 0, 150, a)
    assert (a.allocated_core_seconds, a.covered_seconds, a.used_core_seconds, a.unused_core_seconds) == (300, 10, 5, 15)


@pytest.mark.parametrize("series", [[], [{"values": [[100, "0"], [115, "0"]]}] * 2])
def test_absent_or_ambiguous_pod_data_preserves_reservation_without_claiming_zero_use(monkeypatch, series):
    import httpx

    transport = httpx.MockTransport(lambda request: httpx.Response(200, json={"data": {"result": series}}))
    client = httpx.Client(transport=transport)
    monkeypatch.setattr(allocation.httpx, "Client", lambda **options: client)
    start, end = [datetime.fromtimestamp(t, UTC) for t in (100, 115)]
    job = _observe_job(GitHubJobV1(id=2, name="build", labels=["light"], runner_name="pod-123", status="completed",
                                   started_at=start, completed_at=end), start, end)
    rate = RunnerSkuRateV1(sku="light", runner_label="light", allocated_cores=2)
    rows = allocation.collect([job], [rate], "http://prometheus", "runners")
    assert rows[0].cpu_allocation.used_core_seconds is None
    assert allocation.metrics(rows) == ['ci_runner_cpu_allocated_core_seconds{pool="light"} 30',
                                       'ci_runner_cpu_covered_core_seconds{pool="light"} 0']


def test_measure_samples_clips_to_job_window_and_never_double_counts_overlaps():
    a = RunnerCpuAllocation(pool="jog-8vcpu", cores=8, occupied_seconds=20)
    samples = [
        ResourceSample(start_seconds=95, end_seconds=105, avg_cores=4.0),  # 5s in [100, 120]
        ResourceSample(start_seconds=103, end_seconds=110, avg_cores=6.0),  # 5s non-overlapping [105, 110]
        ResourceSample(start_seconds=105, end_seconds=108, avg_cores=8.0),  # nested duplicate, skipped
        ResourceSample(start_seconds=115, end_seconds=125, avg_cores=2.0),  # 5s in [115, 120]
    ]
    allocation.measure_samples(samples, 100, 120, a)
    assert a.covered_seconds == pytest.approx(15.0)
    assert a.used_core_seconds == pytest.approx(5 * 4.0 + 5 * 6.0 + 5 * 2.0)
    assert a.peak_sampled_cores == pytest.approx(6.0)
