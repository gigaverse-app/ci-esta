"""Namespace prices, billing rounding and selection, from the label to the rendered report."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock

import pytest

from ci_esta import adoption
from ci_esta.ci_observability import allocation
from ci_esta.ci_observability.models import (
    CiObservabilityReportV1,
    ObservedJobV1,
    ObservedStepV1,
    RunnerCostV1,
    RunnerSkuRateV1,
    TimingStatus,
)
from ci_esta.ci_observability.pricing import estimate_job_cost
from ci_esta.ci_observability.providers import parse_plugins
from ci_esta.ci_observability.providers.namespace import NamespaceRate
from ci_esta.ci_observability.report import _runner_cost, render_markdown
from ci_esta.cli import main
from tests.ci_observability.test_jog_support import _jog_report

PLATFORM = "nscloud-ubuntu-24.04-amd64"
L48 = f"{PLATFORM}-4x8"
L48_SKU = "list_20261229_nscloud-ubuntu-24_04-amd64-4x8"
NAME = "nsc-runner-abc123"


def _report(seconds: int = 135) -> CiObservabilityReportV1:
    return _jog_report([L48], runner_name=NAME, seconds=seconds)


def _job(label: str, seconds: int, *, job_id: int = 1) -> ObservedJobV1:
    """One observed job, with GitHub's own rounding beside its wall time."""
    minutes = -(-seconds // 60)
    return _report().billing_jobs[0].model_copy(update={
        "job_id": job_id, "runner_labels": [label], "wall_seconds": float(seconds),
        "rounded_minutes": minutes, "rounding_waste_seconds": float(minutes * 60 - seconds),
    })


def _cost(*jobs: ObservedJobV1, plugins: tuple[str, ...] = ("namespace",)) -> RunnerCostV1:
    return _runner_cost(list(jobs), [], repository_private=True, pricing_plugins=plugins)


@pytest.mark.parametrize("platform,shape,cores,price", [
    *(("ubuntu-24.04-amd64", *row) for row in (
        ("1x2", 1, "0.0015"), ("2x4", 2, "0.003"), ("2x8", 2, "0.006"), ("4x8", 4, "0.006"), ("4x16", 4, "0.012"),
        ("8x16", 8, "0.012"), ("8x32", 8, "0.024"), ("16x32", 16, "0.024"), ("16x64", 16, "0.048"),
        ("32x64", 32, "0.048"),
    )),
    *(("windows-2022-amd64", *row) for row in (
        ("1x2", 1, "0.003"), ("2x4", 2, "0.006"), ("2x8", 2, "0.012"), ("4x8", 4, "0.012"), ("4x16", 4, "0.024"),
        ("8x16", 8, "0.024"), ("8x32", 8, "0.048"), ("16x32", 16, "0.048"), ("16x64", 16, "0.096"),
        ("32x64", 32, "0.096"),
    )),
    *((platform, "4x8", 4, "0.006") for platform in (
        "ubuntu-20.04-amd64", "ubuntu-20.04-arm64", "ubuntu-22.04-amd64", "ubuntu-22.04-arm64",
        "ubuntu-24.04-arm64", "ubuntu-26.04-amd64", "ubuntu-26.04-arm64",
    )),
])
def test_every_platform_and_shape_has_the_published_unit_price(platform, shape, cores, price):
    rate = NamespaceRate.match(f"nscloud-{platform}-{shape}", None)
    assert (rate.allocated_cores, rate.usd_per_minute) == (cores, Decimal(price))


@pytest.mark.parametrize("suffix", [
    "-with-cache", "-with-features", "-with-builders", "-with-cache-with-features", "-with-cache-with-builders",
    "-with-features-with-builders", "-with-cache-with-features-with-builders",
])
def test_option_suffixes_keep_the_price_and_the_full_label(suffix):
    rate = NamespaceRate.match(L48 + suffix, None)
    assert rate.usd_per_minute == Decimal("0.006")
    assert rate.runner_label == L48 + suffix
    assert rate.sku == L48_SKU


@pytest.mark.parametrize("label", [
    "nscloud", "nscloud-ubuntu-22.04", "nscloud-ubuntu-22.04-amd64", "namespace-profile-default",
    "nscloud-macos-sequoia-arm64-6x14", "nscloud-windows-2022-arm64-4x8", "nscloud-ubuntu-18.04-amd64-4x8",
    *(f"{PLATFORM}-{shape}" for shape in (
        "64x128", "64x256", "64x512", "32x128", "32x256", "32x512", "4x12", "04x8",
    )),
    f"{L48}-with-builders-with-cache", f"{L48}-with-cache-with-cache", f"{L48}-with-gpu", f"{L48}\n", L48.upper(),
])
def test_unknown_machines_stay_unpriced(label):
    assert NamespaceRate.match(label, None) is None


def test_price_does_not_depend_on_visibility():
    unknown = NamespaceRate.match(L48, None)
    assert unknown.usd_per_minute == Decimal("0.006")
    assert NamespaceRate.match(L48, True) == NamespaceRate.match(L48, False) == unknown


@pytest.mark.parametrize("seconds,charge", [
    ("0", "0.006"), ("1", "0.006"), ("59", "0.006"), ("60", "0.006"), ("75", "0.006"),
    ("75.001", "0.012"), ("76", "0.012"), ("120", "0.012"), ("135", "0.012"),
    ("135.001", "0.018"), ("150", "0.018"),
])
def test_charge_drops_a_remainder_of_fifteen_seconds(seconds, charge):
    assert NamespaceRate.match(L48, None).charge(Decimal(seconds)) == Decimal(charge)


def test_namespace_is_a_packaged_plugin():
    assert parse_plugins("jog, namespace\nauto") == ("jog", "namespace", "auto")


@pytest.mark.parametrize("label,runner_name,expected", [
    (L48, NAME, Decimal("0.006")), (L48, "build-box", None), (L48, None, None), ("nscloud-ubuntu-22.04", NAME, None),
])
def test_auto_needs_the_runner_name_and_the_exact_label(label, runner_name, expected):
    assert estimate_job_cost([label], 60, runner_name=runner_name, pricing_plugins=("auto",)) == expected


@pytest.mark.parametrize("plugins,expected", [(("namespace",), Decimal("0.006")), (("jog",), None), ((), None)])
def test_explicit_selection_ignores_the_runner_name(plugins, expected):
    assert estimate_job_cost([L48], 60, pricing_plugins=plugins) == expected


@pytest.mark.parametrize("companion", ["nscloud-cache-tag-x", "namespace-features:a=b"])
def test_companion_labels_leave_the_job_unpriced(companion):
    assert estimate_job_cost([L48, companion], 60, runner_name=NAME, pricing_plugins=("namespace",)) is None


@pytest.mark.parametrize("labels", [[L48], [L48, "nscloud-cache-tag-x"]])
def test_an_explicit_rate_wins_and_counts_every_started_minute(labels):
    """61 seconds are two started minutes on GitHub's rule, and one on Namespace's."""
    rate = RunnerSkuRateV1(sku="custom", runner_label=L48, usd_per_minute=Decimal("0.006"))
    assert estimate_job_cost(labels, 61, rates=[rate], pricing_plugins=("namespace",)) == Decimal("0.012")


def test_report_prices_namespace_by_its_own_rounding():
    cost = _report(135).runner_cost
    assert cost.estimated_cost_usd == Decimal("0.012")
    assert cost.rounding_waste_seconds == 0.0
    assert cost.estimated_rounded_runner_minutes == 3
    row, = cost.by_sku
    assert (row.sku, row.runner_label) == (f"namespace:{L48_SKU}", L48)
    assert row.usd_per_minute == Decimal("0.006")
    assert row.rounding_waste_seconds == 0.0


def test_report_names_the_unit_source_and_date():
    rendered = render_markdown(_report(135))
    lines = rendered.splitlines()
    assert f"| `{L48}` | namespace per-minute | 2m&nbsp;15s | $0.0060/m | **$0.0120** |" in lines
    assert f"| Tests | `{L48}` | `{NAME}` | 1 | 135s | $0.0120 | per minute | estimate |" in lines
    assert rendered.count(NamespaceRate.description) == 1
    assert "per-second" not in rendered


def test_description_is_dated_and_states_the_rounding():
    assert NamespaceRate.description == (
        "[Namespace pricing](https://namespace.so/pricing) · 2026-12-29 · pay-as-you-go rate per minute "
        "before credits. Each job is at least one minute; a remainder of 15 seconds or less is dropped."
    )
    assert NamespaceRate.billing_unit == "per minute"


def test_mixed_providers_each_keep_their_own_rule():
    cost = _cost(_job(L48, 75, job_id=1), _job("jog-8vcpu", 61, job_id=2), _job("ubuntu-latest", 61, job_id=3),
                 plugins=("jog", "namespace"))
    assert {row.runner_label: row.estimated_cost_usd for row in cost.by_sku} == {
        L48: Decimal("0.006"), "jog-8vcpu": Decimal("0.004474"), "ubuntu-latest": Decimal("0.012"),
    }
    assert cost.estimated_cost_usd == Decimal("0.022474")
    # Only GitHub's rule wastes the rest of a started minute.
    assert cost.rounding_waste_seconds == 59.0


def test_jog_still_reads_per_second():
    assert "| jog per-second |" in render_markdown(_jog_report(["jog-8vcpu"], seconds=61))


def test_suffix_variants_are_separate_rows_of_one_sku():
    cost = _cost(_job(L48, 60, job_id=1), _job(f"{L48}-with-cache", 60, job_id=2))
    assert {row.runner_label for row in cost.by_sku} == {L48, f"{L48}-with-cache"}
    assert [row.sku for row in cost.by_sku] == [f"namespace:{L48_SKU}"] * 2
    assert cost.estimated_cost_usd == Decimal("0.012")


def test_one_unpriced_namespace_job_withholds_the_total():
    cost = _cost(_job(L48, 60, job_id=1), _job("nscloud-ubuntu-22.04", 60, job_id=2))
    assert cost.estimated_cost_usd is None
    assert [row.runner_label for row in cost.by_sku] == [L48]
    assert cost.unpriced_rounded_runner_minutes == 1


def test_saved_report_renders_the_same_offline():
    report = _report(135)
    rendered = render_markdown(report)
    assert "$0.0120" in rendered
    assert render_markdown(CiObservabilityReportV1.model_validate_json(report.model_dump_json())) == rendered


def test_cores_are_recorded_and_no_log_is_read():
    """The job has a step whose log would be read on a runner known to be a dedicated machine."""
    job, = _report(135).billing_jobs
    step = ObservedStepV1(number=1, name="cpu", status="completed", conclusion="success", started_at=job.started_at,
                          completed_at=job.completed_at, timing_status=TimingStatus.COMPLETE, wall_seconds=135)
    read_job_log = Mock(return_value="")
    row, = allocation.collect([job.model_copy(update={"steps": [step]})], [], None, "runners",
                              pricing_plugins=("namespace",), resource_steps={"cpu"}, read_job_log=read_job_log)
    assert row.cpu_allocation.cores == 4
    assert row.cpu_allocation.allocated_core_seconds == 540
    assert row.cpu_allocation.used_core_seconds is None
    read_job_log.assert_not_called()


def test_adoption_gives_no_namespace_advice(tmp_path: Path):
    workflows = tmp_path / ".github" / "workflows"
    workflows.mkdir(parents=True)
    (workflows / "ci.yml").write_text(
        f"name: CI\non: pull_request\njobs:\n  tests:\n    runs-on: {L48}\n    steps:\n      - run: pytest\n",
        encoding="utf-8",
    )
    report = adoption.inspect(tmp_path)
    job, = (job for workflow in report.workflows for job in workflow.jobs)
    assert job.runner_providers == {}
    assert "Namespace" not in adoption.render(report)


def test_there_is_no_namespace_command():
    with pytest.raises(SystemExit) as exit_info:
        main(["namespace"])
    assert exit_info.value.code == 2


def test_cli_renders_a_saved_namespace_report(tmp_path: Path):
    source, markdown, metrics = (tmp_path / name for name in ("input.json", "report.md", "report.prom"))
    source.write_text(_report(135).model_dump_json(), encoding="utf-8")
    assert main(["render", str(source), "--markdown", str(markdown), "--prometheus", str(metrics)]) == 0
    assert "namespace per-minute" in markdown.read_text(encoding="utf-8")
    cost, = (line for line in metrics.read_text(encoding="utf-8").splitlines()
             if line.startswith("ci_estimated_runner_cost_usd{"))
    assert cost.endswith(" 0.012")
