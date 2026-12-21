# Historical runner sizing and opportunity ranking

`ci-esta sizing` analyzes saved `ci-observability/v1` reports (or `JobSizingSampleV1`
arrays) offline and outputs structured `SizingPlanV1` JSON (`schema_version: "ci-esta/runner-sizing/v1"`).
It owns historical runner sizing, tradeoff quantification, safety guards, and
deterministic opportunity ranking only; it does not render sticky PR comments or
require a separate data service.

## Proven savings vs candidates

Every job decision separates its action (`keep`, `downsize`, `upsize`, `switch_provider`, `hold`)
from its epistemic tier (`proven`, `candidate`, `insufficient`):

| Tier | Meaning | Summary accounting |
| --- | --- | --- |
| `proven` | Direct comparable historical runs exist on both the current runner and the target runner (`>= min_comparative_samples` passing runs each, compatible workload scope, clean reliability, priced attempts, within latency/queue budgets). | Accumulated in `summary.proven_window_savings_usd`. |
| `candidate` | Strong single-runner telemetry passes every guard (sample floor, CPU coverage, peak CPU, peak memory headroom, setup-peak check, retries, price breaks, critical path). Duration and cost are bounded modelled projections. | Accumulated in `summary.candidate_expected_window_savings_usd` and `summary.candidate_conservative_window_savings_usd` (never added to proven savings). |
| `insufficient` | Sparse runs, low CPU coverage, missing peak CPU/memory, occupancy-only data, selective-only scope, or unpriced runner. | Produces `hold`; never recommends `downsize`. |

## Guards and invariants

- **Deduplication and order invariance:** Samples are deduplicated by
  `(repository, run_id, job_id, run_attempt)`, preferring completed terminal
  observations with authoritative cost and fuller telemetry.
- **No downsizing on weak evidence:** Sparse samples (`< min_samples`), low CPU
  counter coverage (`< min_cpu_coverage`), missing peak CPU, missing memory peak
  when shrinking RAM, selective-only cohorts, or unpriced runners emit blockers
  and hold the job.
- **Occupancy vs CPU:** `ShardPoolMeasurement` slot occupancy includes startup
  and I/O waits and is never substituted for CPU utilization (`occupancy_not_cpu`).
  When shard count exceeds target cores, `shards_exceed_target_cores` is flagged.
- **Setup peaks:** Step-level CPU telemetry isolates brief setup CPU spikes
  (`setup_peak_isolated`) so they do not inflate work-phase slowdown, while
  setup-dominated jobs (`setup_dominated`) remain protected. Memory peaks are
  never discounted as transient setup because any peak can OOM the VM.
- **Memory and OOM kills:** Kernel OOM kills (`memory_kills > 0`, including on
  failed attempts) block downsizing and prioritize an `upsize` even when passing
  runs are sparse. Downsizing requires `max_memory_peak_bytes <= target_limit * memory_headroom_ratio`.
- **Queue time and retries:** Queue wait is excluded from runner billing and
  tracked separately in latency and comparative queue-regression checks
  (`queue_time_dominant`, `queue_regression`). Failed attempts and retries are
  amortized into `effective_cost_per_pass_usd`; high retry/failure rates block
  downsizing (`unstable_job_retries`, `failure_rate_regression`).
- **Runner price breaks:** Costs are computed per sample through the existing
  `pricing.py` and `providers` contracts (`per_second` microdollar ceiling for
  Jog, `per_minute` ceiling for GitHub-hosted runners), capturing 60-second
  billing cliffs (`minute_rounding_cliff`), non-linear per-core rates
  (`price_break_eliminates_savings`), and `$0` public runners (`zero_cost_baseline`).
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
