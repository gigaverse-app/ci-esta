"""A sticky uses observed work and known prices without inventing missing evidence."""

from datetime import timedelta
from decimal import Decimal

import pytest

from ci_esta.ci_observability.models import GitHubJobV1, GitHubRunV1, RunnerSkuRateV1
from ci_esta.ci_observability.providers import PLUGINS, PluginRate, parse_plugins
from ci_esta.ci_observability.report import _runner_cost, build_report, render_markdown
from ci_esta.ci_observability.work_selection import WorkDecisionV1, WorkSelectionV1
from tests.ci_observability.builders import RECORDED_AT
from tests.ci_observability.efficiency_builders import pool, report


def priced_report(labels, *, rates=(), public=None, pricing_plugins=()):
    run = GitHubRunV1(id=431, run_attempt=2, head_sha="a" * 40, name="CI", status="completed",
                     created_at=RECORDED_AT, run_started_at=RECORDED_AT)
    observed_at = RECORDED_AT + timedelta(seconds=175)
    if public is not None:
        run = type(run).model_validate({**run.model_dump(), "repository": {"private": not public}})
    job = GitHubJobV1(id=1, name="Tests", run_attempt=run.run_attempt, status="completed", conclusion="success",
                      labels=labels, started_at=run.run_started_at, completed_at=observed_at)
    return build_report(repository="org/repo", pull_request_number=1, run=run, latest_jobs=[job],
                        billing_jobs=[job], commit_statuses=[], gate_selectors=[], observed_at=observed_at,
                        runner_sku_rates=list(rates), pricing_plugins=pricing_plugins)


@pytest.mark.parametrize("labels,rate", [(["ubuntu-latest"], "0.006"), (["ubuntu-24.04"], "0.006"),
                                       (["ubuntu-24.04-arm"], "0.005"), (["windows-latest"], "0.010"),
                                       (["macos-latest"], "0.062"), (["ubuntu-slim"], "0.002")])
def test_standard_hosted_jobs_have_traceable_list_price_estimates(labels, rate):
    measured = priced_report(labels)
    cost = measured.runner_cost
    assert cost.estimated_cost_usd == cost.estimated_rounded_runner_minutes * Decimal(rate)
    assert cost.by_sku[0].sku.startswith("github_20261024_")
    assert "before included minutes" in render_markdown(measured)


def test_public_standard_runners_are_free_when_repository_visibility_is_known():
    measured = priced_report(["ubuntu-latest"], public=True)
    assert measured.runner_cost.estimated_cost_usd == 0
    assert measured.runner_cost.by_sku[0].sku.startswith("github_public_")


@pytest.mark.parametrize("labels", [["self-hosted", "ubuntu-latest"], ["16vcpu-runner"], [],
                                    ["ubuntu-latest", "custom-hardware"]])
def test_unknown_runner_hardware_requires_an_explicit_rate(labels):
    measured = priced_report(labels)
    assert measured.runner_cost.estimated_cost_usd is None
    assert measured.runner_cost.unpriced_rounded_runner_minutes == measured.runner_cost.estimated_rounded_runner_minutes
    assert "runner-sku-rates-json" in render_markdown(measured)


def test_explicit_rate_overrides_defaults_and_custom_hardware_is_preserved():
    rate = RunnerSkuRateV1(sku="custom", runner_label="ubuntu-latest", usd_per_minute=Decimal("0.02"))
    measured = priced_report(["ubuntu-latest"], rates=[rate], public=True)
    assert measured.runner_cost.by_sku[0].usd_per_minute == Decimal("0.02")
    assert measured.runner_cost.by_sku[0].sku == "custom"


@pytest.mark.parametrize("sku,price", [
    ("linux_8_core", "0.022"), ("linux_16_core", "0.042"),
    ("linux_8_core_arm", "0.014"), ("windows_8_core", "0.042"),
    ("windows_8_core_arm", "0.026"), ("macos_l", "0.077"),
    ("macos_xl", "0.102"), ("linux_4_core_gpu", "0.052"),
])
@pytest.mark.parametrize("public", [True, False])
def test_larger_runner_aliases_use_catalog_prices_even_in_public_repositories(sku, price, public):
    alias = RunnerSkuRateV1(sku=sku, runner_label="team-runner")
    measured = priced_report(["team-runner"], rates=[alias], public=public)
    cost = measured.runner_cost
    assert cost.estimated_cost_usd == cost.estimated_rounded_runner_minutes * Decimal(price)
    assert cost.by_sku[0].sku == f"github_20261024_{sku}"


def test_multiple_aliases_can_share_a_sku_without_duplicating_prices():
    aliases = [RunnerSkuRateV1(sku="linux_8_core", runner_label=label) for label in ("build", "test")]
    measured = priced_report(["build"], rates=aliases)
    other = measured.billing_jobs[0].model_copy(update={"job_id": 2, "runner_labels": ["test"]})
    cost = _runner_cost([*measured.billing_jobs, other], aliases)
    assert cost.estimated_cost_usd == Decimal("0.132")
    assert {row.runner_label for row in cost.by_sku} == {"build", "test"}


def test_same_sku_aliases_keep_their_individual_price_overrides():
    aliases = [RunnerSkuRateV1(sku="linux_8_core", runner_label=label, usd_per_minute=price)
               for label, price in (("build", Decimal("0.01")), ("test", Decimal("0.02")))]
    measured = priced_report(["build"], rates=aliases)
    other = measured.billing_jobs[0].model_copy(update={"job_id": 2, "runner_labels": ["test"]})
    cost = _runner_cost([*measured.billing_jobs, other], aliases)
    assert cost.estimated_cost_usd == Decimal("0.09")
    assert {row.runner_label: row.usd_per_minute for row in cost.by_sku} == {
        "build": Decimal("0.01"), "test": Decimal("0.02"),
    }


def test_multiple_matching_aliases_do_not_silently_choose_a_price():
    aliases = [RunnerSkuRateV1(sku="linux_8_core", runner_label=label) for label in ("build", "test")]
    with pytest.raises(ValueError, match="multiple configured SKUs"):
        priced_report(["build", "test"], rates=aliases)


@pytest.mark.parametrize("sku", ["linux_8_core", "private-hardware"])
@pytest.mark.parametrize("price", ["0", "0.03"])
def test_explicit_prices_remain_an_escape_hatch_for_known_and_custom_skus(sku, price):
    override = RunnerSkuRateV1(sku=sku, runner_label="team-runner", usd_per_minute=Decimal(price))
    measured = priced_report(["team-runner"], rates=[override], public=True)
    assert measured.runner_cost.estimated_cost_usd == Decimal(price) * 3
    assert measured.runner_cost.by_sku[0].sku == sku


def test_unknown_sku_without_price_keeps_total_unpriced():
    alias = RunnerSkuRateV1(sku="unknown", runner_label="team-runner")
    measured = priced_report(["team-runner"], rates=[alias])
    assert measured.runner_cost.estimated_cost_usd is None
    assert measured.runner_cost.unpriced_rounded_runner_minutes == 3


def test_standard_alias_uses_public_free_rate():
    alias = RunnerSkuRateV1(sku="actions_linux", runner_label="standard-alias")
    measured = priced_report(["standard-alias"], rates=[alias], public=True)
    assert measured.runner_cost.estimated_cost_usd == 0


@pytest.mark.parametrize("label,price", [("macos-15-large", "0.077"), ("macos-latest-xlarge", "0.102")])
def test_official_larger_runner_labels_resolve_without_configuration(label, price):
    measured = priced_report([label], public=True)
    assert measured.runner_cost.estimated_cost_usd == Decimal(price) * 3


def test_python_execution_uses_measured_shards_before_workflow_jobs():
    measured = report().model_copy(update={"measurements": [pool()]})
    assert "![executed: 2 shards]" in render_markdown(measured)


def test_admission_without_file_inventory_preserves_observed_execution():
    measured = report().model_copy(update={"work_selection": WorkSelectionV1(
        provider="Example", run_id=431, run_attempt=2, head_sha="a" * 40, input_identity="tree",
        decisions=[WorkDecisionV1(name="tests", decision="run", reason="affected input")])})
    assert "![executed: 1 job]" in render_markdown(measured)


def test_partial_pricing_keeps_the_known_breakdown_and_identifies_the_gap():
    measured = priced_report(["ubuntu-latest"])
    job = measured.billing_jobs[0].model_copy(update={"job_id": 2, "runner_labels": ["custom"]})
    cost = _runner_cost([*measured.billing_jobs, job], [])
    assert cost.estimated_cost_usd is None
    assert cost.unpriced_rounded_runner_minutes == 3
    assert len(cost.by_sku) == 1
    sticky = render_markdown(measured.model_copy(update={"runner_cost": cost}))
    assert "partial estimate" in sticky
    assert "actions_linux" in sticky


def test_execution_falls_back_to_started_jobs_with_an_explicit_unit_and_scope():
    measured = report()
    job = measured.latest_attempt_jobs[0]
    skipped = job.model_copy(update={"job_id": 12, "conclusion": "skipped"})
    queued = job.model_copy(update={"job_id": 13, "status": "queued", "conclusion": None, "started_at": None})
    old = job.model_copy(update={"job_id": 14, "run_attempt": 1})
    measured = measured.model_copy(update={"latest_attempt_jobs": [job, skipped, queued, old]})
    sticky = render_markdown(measured)
    assert "![executed: 1 job]" in sticky
    assert "includes setup, checks and reporting" in sticky
    assert "Shard balance" not in sticky
    assert "Sharding &amp; runner efficiency" not in sticky
    assert "publish-shard-measurements" not in sticky


def test_disabled_caches_are_known_outcomes():
    from ci_esta.measurements import CacheMeasurement

    measured = report().model_copy(update={"measurements": [CacheMeasurement(
        run_id=431, run_attempt=2, head_sha="a" * 40, job="tests", scope="env",
        outcome="disabled", sync_seconds=1)]})
    sticky = render_markdown(measured)
    assert "1 disabled</strong> environment caches" in sticky
    assert "unavailable</strong> environment cache hits" not in sticky


@pytest.mark.parametrize("suffix,rate", [
    ("", "0.0012"), ("-4vcpu", "0.0024"), ("-8vcpu", "0.0044"), ("-16vcpu", "0.0088"), ("-32vcpu", "0.0176"),
])
@pytest.mark.parametrize("tier,multiplier", [("jog", 1), ("jog-max", 2)])
def test_jog_catalog_requires_opt_in_and_charges_public_jobs(suffix, rate, tier, multiplier):
    labels = [tier + suffix]
    assert priced_report(labels).runner_cost.estimated_cost_usd is None
    cost = priced_report(labels, pricing_plugins=("jog",), public=True).runner_cost
    assert cost.by_sku[0].usd_per_minute == Decimal(rate) * multiplier


def test_jog_bills_each_attempt_before_summing_and_keeps_github_minutes():
    job = priced_report(["jog-8vcpu"]).billing_jobs[0]
    first = job.model_copy(update={"wall_seconds": 1, "rounded_minutes": 1, "run_attempt": 1})
    retry = job.model_copy(update={"wall_seconds": 61, "rounded_minutes": 2})
    hosted = retry.model_copy(update={"runner_labels": ["ubuntu-latest"]})
    cost = _runner_cost([first, retry, hosted], [], pricing_plugins=("jog",))
    assert cost.billed_attempts == [1, 2]
    assert cost.estimated_cost_usd == Decimal("0.000074") + Decimal("0.004474") + Decimal("0.012")
    override = RunnerSkuRateV1(sku="private", runner_label="jog-8vcpu", usd_per_minute=Decimal("0.02"))
    assert _runner_cost([retry], [override], pricing_plugins=("jog",)).estimated_cost_usd == Decimal("0.04")
    for labels in (["jog-64vcpu"], ["self-hosted", "jog"]):
        unknown = first.model_copy(update={"runner_labels": labels})
        assert _runner_cost([retry, unknown], [], pricing_plugins=("jog",)).estimated_cost_usd is None


def test_plugins_can_use_different_billing_rules_in_one_report(monkeypatch):
    from ci_esta.ci_observability.providers import (
        EXTENSION,
        collect_evidence,
        read_evidence,
        read_job_samples,
        read_job_step_resources,
    )
    from ci_esta.ci_observability.providers.base import (
        JobEvidence,
        ProviderEvidence,
        ResourceSample,
        StepResourceEvidence,
    )
    from ci_esta.cli import main

    class BlockJobEvidence(JobEvidence):
        samples: list[ResourceSample] = []
        steps: list[StepResourceEvidence] = []

        def resource_samples(self) -> tuple[ResourceSample, ...]:
            return tuple(self.samples)

        def step_resources(self) -> tuple[StepResourceEvidence, ...]:
            return tuple(self.steps)

    class BlockEvidence(ProviderEvidence):
        jobs: dict[int, BlockJobEvidence] = {}

        @classmethod
        def collect(cls, repository, workflow, jobs):
            return cls(
                jobs={
                    job.job_id: BlockJobEvidence(
                        billed_cost_usd="0.05",
                        samples=[
                            ResourceSample(
                                start_seconds=job.started_at.timestamp(),
                                end_seconds=job.started_at.timestamp() + 30.0,
                                avg_cores=2.5,
                                step_number=1,
                                step_name="Run",
                            )
                        ],
                        steps=[
                            StepResourceEvidence(
                                step_number=1,
                                step_name="Run",
                                measured_seconds=30.0,
                                avg_cores=2.5,
                                peak_cores=2.5,
                            )
                        ],
                    )
                    for job in jobs
                }
            )

        def section(self, jobs):
            return ["Block provider measurements"]

    class BlockRate(PluginRate):
        evidence = BlockEvidence
        runner_prefix = "block-"
        cli_help = "Block provider command"

        @staticmethod
        def cli(argv):
            return 0 if argv == ["inspect"] else 1

        name = "blocks"
        billing_unit = "per 30s block"
        description = "Example block pricing"

        @classmethod
        def match(cls, label, repository_private):
            if label not in {"build-box", "jog"}:
                return None
            return cls(sku="standard", runner_label=label, usd_per_minute=Decimal("0.02"), allocated_cores=4)

        def charge(self, seconds):
            return ((seconds + 29) // 30) * self.usd_per_minute / 2

    monkeypatch.setitem(PLUGINS, BlockRate.name, BlockRate)
    plugins = parse_plugins("blocks\njog")
    sample = priced_report(["build-box"], pricing_plugins=plugins)
    assert sample.runner_cost.estimated_cost_usd == Decimal("0.06")
    assert "Example block pricing" in render_markdown(sample)
    assert main(["blocks", "inspect"]) == 0
    assert not collect_evidence(sample, None, [], True, ("jog",))
    data = collect_evidence(sample, None, [], True, plugins)["blocks"]
    enriched = sample.model_copy(update={
        "extensions": {EXTENSION: {"blocks": data.model_dump(mode="json")}},
        "runner_cost": _runner_cost(sample.billing_jobs, [], pricing_plugins=plugins, evidence=data.jobs),
    })
    replay = type(sample).model_validate_json(enriched.model_dump_json())
    assert replay.runner_cost.estimated_cost_usd == Decimal("0.05")
    assert read_evidence(replay) == [data]
    assert len(read_job_samples(replay, sample.billing_jobs[0].job_id)) == 1
    assert read_job_step_resources(replay, sample.billing_jobs[0].job_id)[0].peak_cores == pytest.approx(2.5)
    assert "Block provider measurements" in render_markdown(replay)
    job = sample.billing_jobs[0]
    jobs = [job.model_copy(update={"runner_labels": [label]}) for label in ["jog-8vcpu", "ubuntu-latest"]]
    cost = _runner_cost([job, *jobs], [], pricing_plugins=plugins)
    assert cost.estimated_cost_usd == Decimal("0.06") + Decimal("0.012834") + Decimal("0.018")
    assert priced_report(["jog"], pricing_plugins=plugins).runner_cost.estimated_cost_usd is None
    with pytest.raises(ValueError, match="unknown"):
        parse_plugins("unregistered")
