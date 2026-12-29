# Historical runner sizing and opportunity ranking

`ci-esta sizing` analyzes saved `ci-observability/v1` reports (or `JobSizingSampleV1`
arrays) offline and outputs structured `SizingPlanV1` JSON (`schema_version: "ci-esta/sizing-plan/v1"`).
The CLI ranks potential changes and explains each decision in `plan.decisions`.
It never changes runner labels. Namespace runners in the history stay unpriced and are never recommended
from catalog prices.

## Sticky comment

Set `runner-sizing-history` on the CI observability action to a local directory
of trusted prior report JSON files. Keep one report per file directly in that
directory and select a time window with comparable workloads. The action
reads these files locally and makes no extra API requests. It compares earlier
runs of the same repository and workflow, includes the current attempt, and
uses only unambiguous successful jobs with matching runner and measured CPU.
A full workload requires a matching execution decision for the job, run,
attempt and commit. Unknown or selective scope cannot justify downsizing.
A memory kill remains evidence even when workload scope is unknown.

The sticky comment shows the lower of the estimated and billed cost reductions
when both reach 10% after overhead. Historical comparisons are observational.
Use a paired benchmark before changing a runner. Missing or invalid history
leaves the current report intact. Explicit `ci-esta.runner-sizing` extensions
take precedence. The CLI plan and this presentation extension have distinct schemas.

## Proven savings vs candidates

Every job decision separates its action (`keep`, `downsize`, `upsize`, `switch_provider`, `hold`)
from the strength of its evidence (`proven`, `candidate`, `insufficient`):

| Tier | Meaning | Summary accounting |
| --- | --- | --- |
| `proven` | Direct comparable historical runs exist on both the current runner and the target runner (`>= min_comparative_samples` passing runs each, compatible workload scope, clean reliability, priced attempts, within latency/queue budgets). | Accumulated in `summary.proven_window_savings_usd`. |
| `candidate` | Strong single-runner telemetry passes every guard (sample floor, CPU coverage, peak CPU, peak memory headroom, explicit setup-peak check, retries, price breaks, critical path). Duration and cost are bounded modelled projections. | Accumulated in `summary.candidate_expected_window_savings_usd` and `summary.candidate_conservative_window_savings_usd` (never added to proven savings). |
| `insufficient` | Sparse runs, low CPU coverage, missing peak CPU/memory, occupancy-only data, selective-only scope, or unpriced runner. | Produces `hold`; never recommends `downsize`. |

## Guards and invariants

- **Deduplication and order invariance:** Samples are deduplicated by
  `(repository, run_id, job_id, run_attempt)`, preferring completed terminal
  observations with authoritative cost and fuller telemetry.
- **No downsizing on weak evidence:** Sparse samples (`< min_samples`), low CPU
  counter coverage (`< min_cpu_coverage`), missing peak CPU, missing memory peak
  when shrinking RAM, selective-only cohorts, or unpriced runners emit blockers
  and hold the job.
- **Explicit evidence only (unknown stays unknown):** GitHub step names alone
  stay `StepPhase.UNKNOWN` and never authorize discounting a setup CPU peak.
  `setup_peak_isolated` and `setup_dominated` activate only when explicit
  `StepPhase` classifications are present.
- **Savings threshold (`P >= 10%` inclusive):** Cost-saving moves must achieve
  `P >= min_savings_ratio` (default `10%`, inclusive) using exact fractions for
  estimated unrounded savings after slowdown and retry overhead on the affected
  job, in addition to positive billed savings after per-minute / per-second
  billing rounding (`minute_rounding_cliff`, `price_break_eliminates_savings`,
  `zero_cost_baseline`).
- **Occupancy vs CPU:** `ShardPoolMeasurement` slot occupancy includes startup
  and I/O waits and is never substituted for CPU utilization (`occupancy_not_cpu`).
  When shard count exceeds target cores, `shards_exceed_target_cores` is flagged.
- **Memory and OOM kills:** Kernel OOM kills (`memory_kills > 0`, including on
  failed attempts) block downsizing and prioritize an `upsize` even when passing
  runs are sparse. Memory peaks are never discounted as transient setup, and
  downsizing requires `max_memory_peak_bytes <= target_limit * memory_headroom_ratio`.
- **Queue time and retries:** Queue wait is excluded from runner billing and
  tracked separately in latency and comparative queue-regression checks
  (`queue_time_dominant`, `queue_regression`). Failed attempts and retries are
  amortized into `effective_cost_per_pass_usd`; high retry/failure rates block
  downsizing (`unstable_job_retries`, `failure_rate_regression`).
- **Critical path:** Jobs off the critical path absorb projected slowdown up to
  their `p10_slack_seconds`; jobs on the critical path (or with unknown critical
  path) are bounded against `max_critical_path_regression_seconds` and
  `max_critical_path_regression_ratio`.

## Offline CLI usage

```bash
# Analyze saved ci-observability/v1 JSON reports and print SizingPlanV1 JSON
ci-esta sizing path/to/reports/ --output sizing-plan.json

# Include cross-provider modelled comparisons or Jog Max opt-in
ci-esta sizing report1.json report2.json --allow-cross-provider --allow-jog-max
```
