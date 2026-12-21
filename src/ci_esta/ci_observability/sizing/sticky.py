"""Bind offline sizing decisions to measured jobs in the current report."""

from collections import Counter
from collections.abc import Sequence
from decimal import Decimal
from pathlib import Path

from ci_esta.ci_observability.models import CiObservabilityReportV1, RunnerSkuRateV1
from ci_esta.ci_observability.runner_sizing import (
    RUNNER_SIZING_EXTENSION,
    RunnerSizingEvidenceV1,
    SavingsBasis,
    SizingOpportunityV1,
    meets_opportunity_threshold,
)
from ci_esta.ci_observability.sizing.engine import analyze_sizing
from ci_esta.ci_observability.sizing.extract import extract_report_samples
from ci_esta.ci_observability.sizing.models import EvidenceTier, SizingAction, WorkloadScope


def with_sizing_history(
    report: CiObservabilityReportV1,
    directory: Path,
    *,
    rates: Sequence[RunnerSkuRateV1] = (),
    pricing_plugins: tuple[str, ...] = ("auto",),
) -> CiObservabilityReportV1:
    """Use local reports only. Preserve explicit consumer evidence and require an exact current job."""
    run = report.provenance
    if RUNNER_SIZING_EXTENSION in report.extensions or not run.workflow_name:
        return report
    current = extract_report_samples(report, rates=rates, pricing_plugins=pricing_plugins)
    names = Counter(job.name for job in report.latest_attempt_jobs)
    eligible = {
        sample.job_name: sample for sample in current
        if sample.run_id == run.run_id and sample.run_attempt == run.run_attempt
        and names[sample.job_name] == 1 and sample.conclusion == "success"
        and sample.workload_scope == WorkloadScope.FULL and not sample.memory_kills
        and sample.wall_seconds and sample.covered_cpu_seconds and sample.peak_cores is not None
        and len(sample.job_name) <= 300
    }
    if not eligible:
        return report
    samples = list(current)
    for path in sorted(directory.glob("*.json")):
        prior = CiObservabilityReportV1.model_validate_json(path.read_bytes())
        source = prior.provenance
        if (source.repository != run.repository or source.workflow_name != run.workflow_name
                or source.run_id == run.run_id or source.observed_at >= run.observed_at):
            continue
        samples.extend(extract_report_samples(prior, rates=rates, pricing_plugins=pricing_plugins))
    if len(samples) == len(current):
        return report
    plan = analyze_sizing(samples, rates=rates, pricing_plugins=pricing_plugins)
    opportunities = []
    for decision in plan.opportunities:
        out = decision.outcome
        job = eligible.get(out.job_name)
        if (job is None or job.runner_label != out.current_runner or out.action != SizingAction.DOWNSIZE
                or not out.current_cost_per_pass_usd or out.savings_per_pass_usd is None
                or out.estimated_unrounded_savings_ratio is None or out.blocker_codes):
            continue
        # The engine already checked exact pre-rounding savings. Also cap the displayed
        # percentage at the conservative billed saving after overhead and price breaks.
        gain = 100 * min(Decimal(str(out.estimated_unrounded_savings_ratio)),
                         out.savings_per_pass_usd / out.current_cost_per_pass_usd)
        if meets_opportunity_threshold(gain):
            opportunities.append(SizingOpportunityV1(
                job_id=job.job_id, job_name=job.job_name, run_attempt=job.run_attempt,
                current_pool=out.current_runner, recommended_pool=out.target_runner,
                basis=SavingsBasis.MEASURED if out.evidence_tier == EvidenceTier.PROVEN else SavingsBasis.MODELED,
                estimated_net_gain_pct=gain, supported_cost_saving_pct=gain,
            ))
    if not opportunities:
        return report
    evidence = RunnerSizingEvidenceV1(opportunities=opportunities)
    extensions = {**report.extensions, RUNNER_SIZING_EXTENSION: evidence.model_dump(mode="json")}
    return report.model_copy(update={"extensions": extensions})
