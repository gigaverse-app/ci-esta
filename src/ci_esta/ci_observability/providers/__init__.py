"""Only packaged providers can be selected. Workflow data never names code to import."""

from collections.abc import Iterable

from pydantic import ValidationError

from ci_esta.ci_observability.models import CiObservabilityReportV1, ObservedJobV1, RunnerSkuRateV1
from ci_esta.ci_observability.providers.base import (
    JobEvidence,
    PluginRate,
    ProviderEvidence,
    ResourceSample,
    StepResourceEvidence,
    clip_resource_samples,
)
from ci_esta.ci_observability.providers.jog import JogRate
from ci_esta.ci_observability.providers.namespace import NamespaceRate

PLUGINS: dict[str, type[PluginRate]] = {JogRate.name: JogRate, NamespaceRate.name: NamespaceRate}


def parse_plugins(value: str) -> tuple[str, ...]:
    names = tuple(dict.fromkeys(value.replace(",", " ").split()))
    if unknown := set(names) - PLUGINS.keys() - {"auto"}:
        raise ValueError(f"unknown runner pricing plugins: {sorted(unknown)}")
    return names


def plugin_rate(label: str, names: tuple[str, ...], repository_private: bool | None,
                runner_name: str | None = None) -> PluginRate | None:
    """Ambiguity is unpriced, regardless of registry or input order."""
    enabled = set(names) - {"auto"}
    if "auto" in names and runner_name:
        enabled.update(name for name, plugin in PLUGINS.items()
                       if plugin.runner_prefix and runner_name.startswith(plugin.runner_prefix))
    matches = [rate for name in enabled if (rate := PLUGINS[name].match(label, repository_private)) is not None]
    return matches[0] if len(matches) == 1 else None


EXTENSION = "ci-esta.runner-providers"


def collect_evidence(report: CiObservabilityReportV1, workflow: str | None, rates: list[RunnerSkuRateV1],
                     private: bool | None, plugins: tuple[str, ...]) -> dict[str, ProviderEvidence]:
    from ci_esta.ci_observability.pricing import matching_rate

    if not plugins:
        return {}
    groups: dict[str, list[ObservedJobV1]] = {}
    for job in report.billing_jobs:
        if job.wall_seconds is None or job.status != "completed" or job.conclusion == "skipped":
            continue
        rate = matching_rate(job, rates, private, pricing_plugins=plugins)
        if isinstance(rate, PluginRate) and rate.evidence:
            groups.setdefault(rate.name, []).append(job)
    result = {}
    for name, jobs in groups.items():
        model = PLUGINS[name].evidence
        assert model is not None
        try:
            data = model.collect(report.provenance.repository, workflow, jobs)
            if data is not None:
                result[name] = data
        except Exception as exc:
            # Provider APIs are optional. Never echo HTTP response bodies or credentials.
            print(f"::warning::Runner measurements unavailable for {name} ({type(exc).__name__})")
    return result


def read_evidence(report: CiObservabilityReportV1) -> list[ProviderEvidence]:
    raw = report.extensions.get(EXTENSION)
    result = []
    if isinstance(raw, dict):
        for name, plugin in PLUGINS.items():
            if plugin.evidence and name in raw:
                try:
                    result.append(plugin.evidence.model_validate(raw[name]))
                except ValidationError:
                    continue
    return result


def evidence_jobs(evidence: Iterable[ProviderEvidence]) -> dict[int, JobEvidence]:
    """Flatten provider-keyed evidence into a job-ID lookup; each job matches at most one provider."""
    return {job_id: row for data in evidence for job_id, row in data.jobs.items()}


def read_job_evidence(report: CiObservabilityReportV1) -> dict[int, JobEvidence]:
    """Read all validated provider job observations from a saved report, offline."""
    return evidence_jobs(read_evidence(report))


def read_job_samples(report: CiObservabilityReportV1, job_id: int) -> tuple[ResourceSample, ...]:
    """Read native provider interval samples for one job from a saved report, offline."""
    for data in read_evidence(report):
        if job_id in data.jobs:
            return data.job_samples(job_id)
    return ()


def read_job_step_resources(report: CiObservabilityReportV1, job_id: int) -> tuple[StepResourceEvidence, ...]:
    """Read native provider per-step resource summaries for one job from a saved report, offline."""
    for data in read_evidence(report):
        if job_id in data.jobs:
            return data.job_step_resources(job_id)
    return ()


__all__ = [
    "EXTENSION",
    "PLUGINS",
    "JobEvidence",
    "PluginRate",
    "ProviderEvidence",
    "ResourceSample",
    "StepResourceEvidence",
    "clip_resource_samples",
    "collect_evidence",
    "evidence_jobs",
    "parse_plugins",
    "plugin_rate",
    "read_evidence",
    "read_job_evidence",
    "read_job_samples",
    "read_job_step_resources",
]
