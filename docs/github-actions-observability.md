# Measure GitHub Actions latency and runner cost

CI-esta reads GitHub's run and job APIs and writes one versioned JSON report, a human-readable Markdown summary and bounded Prometheus metrics. No hosted CI-esta service is required.

Start with the [public-action quickstart](quickstart.md#report-a-completed-workflow).
The reusable-workflow alternative below additionally owns artifact upload.

Historical full-suite reference discovery is optional: it lists one recent page
of matching artifacts and downloads at most ten candidates to find five comparable
samples. If those samples are unavailable, the savings estimate stays unknown.
It does not traverse the repository's retained artifact history or affect validation.
A full-suite execution does not need this savings lookup. A throttled download
stops further batches. First-attempt reporting reuses its latest-job snapshot for
billing; reruns still collect their attempt history. See the
[discovery policy](evidence-discovery.md) for the distinct proof and pricing rules.

## Add a reporting job

For CI that already has a long critical path, prefer a separate completed-run
observer. CI-esta uses this arrangement itself: reporting reads a finished run
and cannot delay or decide its validation result. One reusable workflow owns
the report installation and artifact publication; consumers only declare their
source workflows and exact gate names.

```yaml
name: CI observability
on:
  workflow_run:
    workflows: [CI]
    types: [completed]
permissions:
  contents: read
  actions: read
  checks: read
  pull-requests: write # Only to post the sticky; use read to keep the report in the job summary.
jobs:
  report:
    uses: gigaverse-app/ci-esta/.github/workflows/report.yml@v1
    with:
      run-id: ${{ github.event.workflow_run.id }}
      run-attempt: ${{ github.event.workflow_run.run_attempt }}
      head-sha: ${{ github.event.workflow_run.head_sha }}
      required-gates-json: '[{"kind":"actions_job","job_name":"Validation gate"}]'
      pull-request-number: ${{ format('{0}', github.event.workflow_run.pull_requests[0].number || '') }}
      post-sticky: true
      sticky-workflow: CI
```

The observer must land on the default branch before `workflow_run` triggers it.
It observes success, failure and cancellation. The reusable workflow checks out
CI-esta at its own commit (`job.workflow_sha`), so one pin covers the workflow
and the reporter; it never checks out the observed commit or executes its code,
which also makes fork PRs safe to observe. Artifacts uploaded by a fork's run
are ignored, and every path or name taken from a run is escaped before it is
rendered. The resulting workflow summary and `ci-esta-<run-id>-<attempt>`
artifact contain Markdown, versioned JSON and Prometheus metrics. Inspect
`collection_status` before using partial or unavailable measurements. An empty
gate list leaves gate latency unassessed while still reporting jobs, steps and
runner time.

GitHub's generic jobs listing can briefly lag a completed workflow. When its
run metadata is terminal but jobs still appear active, the reporter refreshes
once through the exact-attempt endpoint. Terminal evidence for the same job
and attempt also replaces stale accrued entries in the billing view. If the
refresh fails or remains inconsistent, the report keeps the available evidence
and marks collection partial; it never infers a job's success from run success.
Live workflows keep their ordinary snapshot without this extra request.

The reusable workflow declares no permissions of its own: the caller's grant is
the ceiling. Grant `pull-requests: write` only when `post-sticky` is true.

Lane plans use `lane-selection-artifact: test-lane-selection` by default. For
file selection, explicitly pass `test-selection-artifact: test-impact-explanation`
and, if produced by your full runs, `full-suite-reference-artifact: ci-full-suite-reference-v1`.
These two inputs default to empty to preserve existing callers. The current
reporter loads file explanations only with `post-sticky: true`; a missing
reference leaves savings unmeasured. This configures observation, not test execution.

`actions/test-impact@v1` defaults to the selector's reason-bearing explanation format;
override `explanation-format: '1'` when sending its artifact to a legacy reader.
The sticky shows the recorded selection reason beside its file counters and inside
the collapsed details. An older full-suite artifact without a reason explicitly
says its trigger was not recorded. The reporter never infers a trigger from the
current run attempt or labels. Direct pytest-selective action users can request
`explanation-format: '2'` after upgrading their report reader; its default format
remains compatible with older strict readers.

### What the sticky shows

Add [measured-impact pairs](measured-impact.md) to preserve verified optimization
results inside CI time and cost. Bun execution artifacts show structured counts,
wall time and fallback reasons without installing pytest-selective. Timeline and
critical-path diagnostics are always collapsed, including reports with no tests.

The visible part is one board. It keeps the same shape from the first comment to the last:

```text
[icon] First job failed at 3m 22s
Test unit behavior · runner, at step `Run the planned shards`. Required check failed 18s later.
+------------------------------------------------------------------+
| [===== the run's clock, with a minute ruler under it =====]      |
| How the 3m 40s were spent.                                       |
|   one row per job that set the finish time: dots waited, bar ran |
| Tests: 26 of 1,252 files selected, 4 shards ran, shard 4 failed. |
| Lanes: 0 of 2 rested.                                            |
|   one row per lane: ran and why, rested and on whose pass        |
+------------------------------------------------------------------+
> Checks      every job on one clock, its wait and run, the slowest steps, the critical path
> Test plan   why these tests and lanes, and the receipts behind them
> Runners     shard durations, measured CPU, estimated cost
workflow · run, attempt, commit
```

| Moment | Headline | Body |
| --- | --- | --- |
| CI started | "CI is running. It usually takes 1 to 4 minutes." | which earlier runs that comes from |
| Plan known | the same | the selected test files and what each lane will do |
| Passed | "Passed in 4m 42s" | the board and the folds |
| Failed | "First job failed at 3m 22s" | the failing job and step, then the board |
| Jobs still open | "Required check passed at 2m 1s" | which jobs had not finished when this was written |
| Not provable | "CI finished, but no required check proves a pass" | which required check was not found |

While CI runs the sticky never shows elapsed time, progress or running counts: they would be
wrong between two edits. Only the start and plan pages say that CI is running, because a later
page replaces them. Any other page may be the last one, so it states only what stays true.

A **lane** is a check that can rest: when matching inputs passed it earlier, that result counts.
A rested lane has no bar, because its time was not spent in this run; its row links the earlier
pass and says how long that took. A lane unselected by the lane or work plan is shown as "skipped
(not affected by this change)"; a job GitHub skipped without that plan or an earlier pass is "not
run (skipped)". The reason a lane ran comes from the plan's recorded decision, and an unrecorded
reason is not guessed.

Waiting is time from a job being ready to a runner starting it. Every bar and dot is drawn on
one scale, and each picture has a sentence saying the same thing for readers without images.
Comments over GitHub's limit replace whole folds by a line saying so, and then count most lane names instead of listing them.
Enable `analyze-critical-path` to read the source workflow topology at its
verified revision and compute dependency paths and execution slack. Timing
adjacency alone is not a dependency edge; unsupported topology stays unavailable. A pull request keeps one sticky per `sticky-key`; each
new run updates it in place. The publisher compares source run, attempt, completed
gates and observation time before replacing a report.

### What the comment says

One comment follows a run from start to finish, and one renderer
([`board.py`](../src/ci_esta/ci_observability/board.py)) draws every moment of it.

| Moment | Headline | Below it |
|---|---|---|
| CI starts | CI is running, and how long it usually takes | The plan is not ready yet |
| Plan known | The same | Selected tests, and why each lane rests or runs |
| Passed | Passed in 3m 14s | How that compares with the usual time, the run's clock, tests, lanes, then three folds |
| Failed | First job failed at 3m 22s | The job, its failing step and when the required check failed, then the same page |
| Required checks passed, but not the whole run | Required check passed at 2m 1s | The jobs that failed, were cancelled or had not finished, then the same page in neutral colors |
| Failed, and no listed job says why | CI failed | That no listed job explains it |
| Cancelled | CI was cancelled, or Required check was cancelled at 1m 30s | The same page. If a job had already failed, that failure leads instead |

Rules the page keeps:

- While CI runs it never shows time passed, time left or counts of finished jobs: they would be wrong before the next edit.
- It turns green only when every required check passed, no other job failed, was cancelled or is unfinished, and
  GitHub does not say that the run ended badly. The one exception is the job that posts the comment. The action finds it and records it in the report as `ci-esta.publisher-job-id`.
- A lane is **rested** only with proof of the earlier pass, and **skipped** as unaffected only when the lane or work plan explicitly leaves it out. A lane GitHub skipped without either is **not run (skipped)**, with no cause invented.
- A failed job leads the page even when no required check was named.
- Failed, cancelled and passed are said only of a job, a required check or a run that GitHub says ended that way, and
  a time only beside the one it belongs to. [`test_every_state.py`](../tests/ci_observability/test_every_state.py) checks this for every combination of a small run.
- A missing value is called unknown, never zero. A reuse receipt that could not be checked is counted as that, not as "none rested".
- The usual time is the range that held at least 8 in 10 of up to 20 earlier passing PR runs, from the run's creation to its last
  required check. A run counts only if it had ended before this one started and passed every required check. Under 5 such
  runs, or with a required check that is a commit status or is named by its runner, there is no prediction.

### Optional runner pricing plugins

`runner-pricing-plugins` accepts packaged plugin names separated by commas or
newlines. An empty list preserves GitHub and explicit pricing. The reporter
resolves explicit label mappings first, then official GitHub labels, then
enabled plugins for single-label jobs. `auto` enables plugins whose runner name prefix matches. Two plugins claiming one label leave
it unpriced. The input never loads code from the workflow or repository.

To estimate [Jog and Jog Max](https://usejog.com/docs/pricing/) costs, add
`runner-pricing-plugins: jog` under `with` on the report workflow or the
`ci-observability` action. This changes reporting
only and never selects a runner. CI-esta recognizes one exact label per job,
`jog` or `jog-max` for two cores, or either name with a `-2vcpu`, `-4vcpu`, `-8vcpu`,
`-16vcpu` or `-32vcpu` suffix. The catalog also supplies allocated core
counts. It cannot infer CPU utilization.

Jog uses the same rates for public and private jobs. Each timed attempt costs
wall seconds times USD/min divided by 60, [rounded up to a microdollar](https://usejog.com/docs/costs/).
For example, a 61-second `jog-8vcpu` job costs an estimated $0.004474 before
credits. Explicit label mappings override the catalog and keep per-minute
billing. Mixed runs sum the individual charges. An unknown timed runner
still withholds the total. Rounded minutes remain a GitHub comparison.
Plugin-priced jobs add nothing to minute-rounding waste, which measures GitHub's
rule. Use `estimated_cost_usd` for the provider-aware estimate and
`raw_runner_seconds` for elapsed usage.

To estimate [Namespace](https://namespace.so/pricing) costs, set
`runner-pricing-plugins: namespace`. It prices one exact
[`nscloud-{os}-{arch}-{shape}` label](https://namespace.so/docs/reference/github-actions/runner-configuration)
per job: Ubuntu 20.04, 22.04, 24.04 and 26.04 on amd64 and arm64, and Windows 2022
on amd64, in shapes `1x2`, `2x4`, `2x8`, `4x8`, `4x16`, `8x16`, `8x32`, `16x32`,
`16x64` and `32x64` (vCPUs x GB of memory). The suffixes `-with-cache`,
`-with-features` and `-with-builders` are accepted in that order. A minute costs
$0.0015 times the larger of vCPUs and half the memory in GB, doubled on Windows.
That is the pay-as-you-go rate checked on 2026-12-29. Each job counts as at least
one minute, and [a remainder of 15 seconds or less is dropped](https://namespace.so/docs/architecture/compute/machine-shapes):
75 seconds is 1 minute and 76 seconds is 2. The estimate covers machine minutes only.

Labels without a shape or architecture, `namespace-profile-*` labels, macOS,
64-vCPU machines, machines over 64 GB and any other shape or spelling stay unpriced.
So does a job with more than one label, including a cache-tag or feature label.
Map one of its labels under [Explicit runner rates](#explicit-runner-rates) to
price it; that counts every started minute. `auto` also needs a runner name
beginning with `nsc-runner-`, a format Namespace does not document, so
`namespace` is the dependable setting. See [Choose a runner provider](runner-providers.md).

To contribute another provider, implement the internal `PluginRate` contract
in `src/ci_esta/ci_observability/providers/` and register it in `PLUGINS`.
Supply a unique name, billing unit, dated source, exact label lookup, optional
core count and a per-attempt USD calculation. The v1 report identifies the
provider as `name:sku`. A SKU name starts with a lowercase letter and allows only
lowercase letters, digits, `_` and `-`, up to 64 characters. `ci-esta sizing`
prices only Jog, GitHub and explicit rates. For name-based detection, define `runner_prefix`. Set
`dedicated_vm` only when host counters describe the job. A provider may attach
a `ProviderEvidence` model for optional collection, offline rendering and
Prometheus metrics. Job IDs join observations to attempts. Test missing data,
billing boundaries, mixed providers and offline replay. See the [Jog example](jog.md).

### Explicit runner rates

The reusable workflow forwards `runner-sku-rates-json` to the same accounting
code as direct action callers. CI-esta owns the standard and larger-runner price
catalog, keyed by GitHub billing SKU. Map organization runner names to those SKUs:

```yaml
runner-sku-rates-json: >-
  [
    {"sku":"linux_8_core","runner_label":"8vcpu-runner"},
    {"sku":"linux_16_core","runner_label":"16vcpu-runner"}
  ]
```

Omitting `usd_per_minute` uses the built-in
[GitHub list rates](https://docs.github.com/en/billing/reference/actions-runner-pricing)
(verified 2026-10-24; standard labels last checked 2026-12-29). Recognized single-label standard runners are priced without
configuration; known public repositories use their free standard-runner rate.
When visibility is absent, the rate is explicitly a list-price estimate.
The catalog covers standard runners and GitHub's published x64, arm64, macOS and
GPU larger-runner SKUs. Official larger macOS labels also resolve automatically.
Larger runners remain billable in public repositories. Organization runner names
need an explicit label-to-SKU mapping; their names are never parsed to guess hardware.
Multiple labels may map to one SKU.

For negotiated prices, self-hosted hardware or a SKU outside the catalog, supply
`usd_per_minute` as an escape hatch. It overrides the catalog and public free rate,
including when explicitly set to zero:

```yaml
runner-sku-rates-json: '[{"sku":"private_pool","runner_label":"build-pool","usd_per_minute":"0.015"}]'
```

Unknown SKUs without an explicit price leave that usage unpriced and withhold the
total; the report still shows known prices. Catalog-derived SKU names include
their verification date in the output for provenance. Existing configurations
with explicit prices remain supported. Deploy the CI-esta release containing
catalog mappings before adopting mappings without prices in consumers of `@v1`.
Maintain those overrides for your account. Cost is a per-job rounded-minute
estimate before allowances and discounts, not an invoice. Automatic SKU names
record the source: `github_20261024_*` for list rates and `github_public_*` for
free public standard runners. The existing JSON shape remains compatible with
older v1 readers. Unmatched timed jobs withhold the total, while the known subtotal
breakdown and count of unpriced runner minutes remain visible.

Set `sticky-workflow` to the exact source workflow name that owns the PR comment.
Other observed workflows still produce summaries and artifacts. Keep `sticky-key`
stable across upgrades: distinct keys deliberately create distinct comments, and
sharing a key does not combine unrelated reports.

The reusable workflow serializes report jobs per PR without cancelling an active
publisher. Consumers do not need to copy its concurrency block. Direct action
callers use the same publication code; they should serialize overlapping jobs
if they need strict ordering, since GitHub's comment API has no atomic upsert.
The publisher reads its edit back once and repairs an older page that landed on
top of it. An edit that lands later is not seen, so `sticky-phase` needs the shared
group described in [evidence reuse](evidence-reuse.md#explain-the-plan-on-a-pull-request).
`ci-esta adoption` reports a workflow whose reporting jobs do not share one. It checks one
workflow at a time: give writers in different workflows the same group yourself.
The publisher also repairs matching owned duplicates, including a concurrent first
create: it keeps the oldest permalink, saves the newest snapshot there, then
removes redundant comments from the same bot or authenticated user. Other people's comments, other keys and
malformed duplicate snapshots are preserved. A failed save never deletes the
other report. This recovery is not a cross-workflow lock.

When the required-gate configuration changes, a newer report can replace the old
report even if the new aggregate gate replaces several individual gates. Within
one gate configuration, a partial observation cannot replace a more complete one.
Older runs and attempts cannot overwrite a newer source run. Existing snapshot
markers without gate identities remain readable.

Install these inputs only after the release containing them is available at
`@v1`. Automatic `workflow_run` observers load their definition from the default
branch; changing a PR branch does not update that observer until merge.

The board's drawings live in [`docs/assets/board`](assets/board/). Comments already posted
load them from `main`, so a restyled drawing reaches them too: keep its meaning, or give it a new
name and leave the old file in place. The tiles and icons share the logo's shape: a rounded square
with one thick white mark.

### Execution measurements

CI-esta discovers `ci-esta-reuse-*`, `ci-esta-shards-*`, `ci-esta-cache-*` and
`ci-esta-image-*` artifacts in the observed
run. Each contains one versioned JSON record bound to its run ID, attempt and head
SHA. Old-attempt and fork artifacts cannot explain the current attempt. Measurement
errors stay visible in `measurement_errors` without removing the timing report.

`resolve-lane-evidence` publishes the successful source job IDs and input receipt
it actually admitted. The reporter counts only lanes whose current jobs were
skipped and re-reads the source jobs' GitHub timestamps. Their durations estimate
runner work avoided; they do not measure wall-clock savings or billed minutes.
The same proof job is never added twice. Selection and evidence reuse can overlap,
so their historical estimates must not be added together.

`setup-cached-uv` records hit, miss, repaired, disabled or unavailable only after locked
synchronization succeeds. These counts describe complete environments, separately
from uv's download cache. `reuse-ecr-image` records successful digest-preserving
promotions. Neither a cache hit nor an image promotion establishes seconds saved
without a comparable cold run or build. Existing Docker cache signals are retained
in the same avoided-work section.

Artifacts are used because GitHub's jobs API omits the inner steps of composite
actions. Cache measurement includes the duration of environment validation and
locked sync; disabled and unavailable restores do not count as cache misses.
Disabled caches are shown as disabled, and an absent cache record as not recorded.

`ci-esta-pytest run-local` now writes `ci-esta-shards.json` in its log directory
after all children exit, including on test failure. Publish it from each pool:

```yaml
- name: Publish shard execution intervals
  if: always()
  uses: gigaverse-app/ci-esta/actions/publish-shard-measurements@v1
  with:
    path: pytest-logs/ci-esta-shards.json
    pool: ${{ matrix.first }}-${{ matrix.last }}
```

Use the actual `--log-dir` and the pool keys from your matrix. Slot occupancy is
the sum of observed child-process durations divided by allocated slots times
pool wall time. It includes Python startup and subprocess waits. It is not CPU
utilization. Global occupancy is withheld when pools overlap or any configured
shards are missing. Per-pool wall, visible logical CPUs, idle slot-time, tail/median,
exit codes and all intervals remain available. Quota, throttling and duration
prediction error stay unknown without separate measurements. JUnit aggregate
durations remain visible but cannot substitute for process intervals.

#### Workload activity evidence

The existing artifacts can carry a runner name, UTC start and end timestamps,
activity and producer. Upgrade the reporter before independently pinned producers.
New readers accept older v1 artifacts. Older strict readers can reject additional fields.

- `setup-cached-uv` and `setup-cached-bun` record dependency setup.
  `report-cache` records a cache operation without inventing a time window for earlier steps.
- `ci-esta-pytest run-local` identifies pytest only when every shard records a
  session through `ci_esta.testing.pytest_provenance`. The per-shard
  `pytest_seconds` value excludes wrapper overhead. Mixed, uninstrumented and
  collection-only pools retain the generic `shard_processes` label.
- Standalone pytest sessions and timed producers emit `[ci-esta-op]` on GitHub
  Actions. The reporter reuses logs it already reads for CPU measurements.
  It retains structured markers only and drops the set if a log exceeds 64 markers.
  No extra API requests or artifact uploads are needed.

`ci_esta.ci_observability.workload.interpret_workloads(report, job_logs=...)`
matches observations by run, attempt, commit and runner or log job ID.
Timestamps must fit a unique GitHub step to identify the operation there.
Explicit cache step names can also bind uniquely. Ambiguous evidence stays
with the job or run. The runner table preserves the step name and can add
a proven activity, for example `Compile (includes pytest)`. CPU measurements
cover the step. A mixed step keeps its original label.

### Diagnose a saved run

Run `ci-esta diagnose report.json --output diagnostics.json` to inspect a saved
report offline. The result separates time waiting on prerequisites, dispatch,
runner queue, execution and overlapping work. Missing timestamps stay unknown.
An observed path can include idle time, so a faster step may have no effect on
the gate if another prerequisite finishes later.

Each measured phase records its evidence source. A job-wide CPU counter cannot
establish which step peaked. Step names provide hints only. When a workflow
owner knows the purpose of a custom step, they can supply an explicit mapping
such as `--phase-override "Prepare environment=setup"`. Mixed or partially
observed steps retain their own classification.

To compare runner costs across saved runs, use [historical runner sizing](runner-sizing.md).
The guide explains which jobs qualify for a savings estimate and how to supply
history to the sticky comment.

For a report inside the original workflow instead:

Run this after your existing aggregate gate. Replace `Validation gate` with its exact display name. Use the published `@v1` action.

```yaml
report:
  needs: gate
  if: ${{ always() }}
  permissions:
    contents: read
    actions: read
  runs-on: ubuntu-latest
  steps:
    - uses: gigaverse-app/ci-esta/actions/ci-observability@v1
      with:
        github-token: ${{ github.token }}
        required-gates-json: '[{"kind":"actions_job","job_name":"Validation gate"}]'
        post-sticky: 'false'
        test-selection-artifact: ''
        full-suite-reference-artifact: ''
```

The action installs its Python reporter in an isolated temporary environment. It does not need your application's Python environment or a repository checkout. Composite actions require Bash; the reporting action is validated on Linux runners. The CLI supports Python 3.11+; use the current CI matrix for tested platforms.

An Actions gate selector must provide exactly one of `job_name` (the job's display name, recommended) or legacy `runner_name` (the machine identity from GitHub's API). They are different fields. Duplicate matches leave the gate unobserved rather than choosing an arbitrary job.

Outputs `report-file`, `markdown-file` and `prometheus-file` identify the generated files. Archive them using `actions/upload-artifact`. Reporting steps are best effort; a telemetry outage must not decide whether application validation passes.

To post a sticky PR report, supply `pull-request-number`, set `post-sticky: 'true'`, and grant `pull-requests: write` only in a trusted context. The local CLI never posts comments.

## What the numbers mean

| Measurement | Meaning and limit |
| --- | --- |
| Required-gate elapsed time | Time to the explicitly configured gates, from creation on attempt 1 or the rerun attempt start; topology analysis is a separate opt-in |
| Job admission delay | Time before the first job starts, which can include approvals and runner queueing |
| Longest runner wait | The longest time any job waited for a runner after GitHub queued it; unknown, not zero, when a job has no queue time |
| Runner seconds | Observed timed jobs across attempts, including retries |
| Slowest step per job | Latest-attempt API step durations, with links to job logs; all steps remain in the JSON report |
| Rounded runner minutes | Sum of per-job ceiling-rounded durations; an estimate, not a GitHub invoice |
| Dollar estimate | Explicit runner rates or GitHub SKU catalog prices multiplied by rounded minutes; withheld when any timed job is unpriced |
| Overlapping prior runs | Observed cost of prior PR runs that overlap the current run |
| Test-selection savings | Optional comparison with comparable full-suite timing references; not a guaranteed counterfactual |

Use `runner-sku-rates-json` for label-to-SKU mappings and optional price overrides. GitHub plans, included usage and discounts are outside this report. Missing gate configuration or API data produces a partial/unavailable report rather than invented precision. Exact run IDs and SHAs belong in the JSON report, not Prometheus grouping labels.

Step timing distinguishes completed, accrued and unavailable measurements. Missing,
skipped or reversed timestamps stay unavailable; a completed step with identical
timestamps is a measured zero at GitHub's timestamp precision. Steps explain job
time and are never added to runner usage. Older v1 reports without steps still load.

## Report JSON fields

`ci-observability.json` follows `CiObservabilityReportV1`. These are the fields a
before/after comparison usually needs. Times are seconds; `null` means unmeasured,
never zero.

| Field | Meaning |
| --- | --- |
| `collection_status`, `collection_errors` | `complete`, `partial` or `unavailable`, and why. Trust no number from a report that is not `complete` without reading the errors. A missing or wrong token gives `unavailable`. |
| `provenance.run_id`, `.run_attempt`, `.head_sha`, `.workflow_name` | The observed source run, not the observer's own run. Cite these with every number. |
| `required_gates[].display_name`, `.conclusion`, `.matched` | Each `--gate` you named and whether a job with that exact name was found. |
| `required_gates[].elapsed_from_creation_seconds` | Workflow creation to that gate completing: the time a PR author waits. |
| `merge_ready_from_creation_seconds` | The same, for the last of all named gates; `null` unless every named gate matched and succeeded. |
| `workflow_job_admission_delay_seconds` | Run creation to the **first** job's start. Other jobs can wait much longer; see the next row. |
| `longest_job_queue_seconds`, `longest_job_queue_name` | The longest runner wait (queued to started) of any job, for example a macOS job waiting for a runner. `null` when any started job has no queue time. |
| `latest_attempt_jobs[].queue_seconds` | That job's own runner wait, queued (after its `needs` finished) to started. |
| `runner_cost.raw_runner_seconds` | Summed wall time of every timed job, across attempts. Compare layouts with this. |
| `runner_cost.estimated_rounded_runner_minutes` | The same with each job rounded up to a whole minute, as GitHub bills; an estimate, not an invoice. |
| `runner_cost.estimated_cost_usd` | Rounded minutes times known runner rates; `null` when any job's runner is unpriced. Public-repository standard runners are free. |
| `latest_attempt_jobs[].name`, `.wall_seconds`, `.conclusion` | Each job of the latest attempt and its duration. |
| `latest_attempt_jobs[].steps[].wall_seconds` | Step durations, to separate setup from tests inside a job. |
| `longest_latest_job_name`, `longest_latest_job_seconds` | The longest job; not necessarily on the critical path. |
| `critical_path.elapsed_seconds`, `.execution_seconds` | With `--critical-path`: the observed dependency chain to the gate, and the same chain with waiting removed. |
| `critical_path.observed_path`, `.execution_path` | The job names on those chains. |

`billing_jobs` lists every timed job across attempts; `latest_attempt_jobs` only
the latest attempt. Use the latest attempt for elapsed time and both for cost.

## Local reports and offline rendering

```bash
uv tool install --upgrade --refresh 'ci-esta[selection]>=1.11,<2'  # --refresh: see releases from the last minutes
ci-esta --version                                                   # confirm the release on PATH
# Set GITHUB_TOKEN or GH_TOKEN in your environment; do not put it in command history.
ci-esta report --repository owner/repo --run-id 123456 --gate 'Validation gate'
ci-esta render ci-esta-report/ci-observability.json \
  --markdown report.md --prometheus report.prom
```

The selection extra adds pytest-selective (and pytest), which `ci-esta check-workflow`,
`ci-esta lanes`, `ci-esta-pytest plan` and `ci-esta-pytest merge` need; without it they
exit with the install command instead. Base reporting alone (`ci-esta report`, `render`,
`adoption`) needs neither. In a test environment, add `ci-esta[pytest]` for the pytest plugins. The Actions for evidence, gates and change collection do not require a Python application or pytest.

## Prometheus without unbounded labels

`publish-prometheus-snapshot` replaces one stable Pushgateway group using HTTP PUT. It includes repository identity and allows additional bounded labels such as environment or service. Never group by run ID, commit SHA or branch. `failure-mode: warn` is the default; use `fail` only when publication itself is required.

The reporter supports a repository-neutral extension:

```json
{"pytest":{"shard_count":4,"wall_seconds":78,"total_test_seconds":293}}
```

Pass that JSON through `extensions-file`. Existing `backend` and `ai` enrichment profiles remain compatibility adapters for the source consumers, not requirements for new adopters. See [project integrations](integrations.md) for the selection explanation contract.
