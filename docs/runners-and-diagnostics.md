# Runner capacity, shard pools and hang diagnostics

Choose runner capacity and test concurrency separately. A larger runner helps only
when the critical path uses its CPU or memory. Record queue time, dependency and
service setup, slowest shard, summed runner time and cgroup throttling before
changing either. `nproc` alone does not establish the available CPU quota.

## One large runner

Gigaverse backend uses its organization-provisioned `16vcpu-runner` label with up
to twelve concurrent serial pytest processes. The label is consumer configuration,
not a label GitHub provides to every repository. Its October 8 measurements favored
twelve over fourteen shards; this is a historical recipe, not a universal optimum.
Retain the consumer's database, Redis, temporary directory and artifact isolation
for each shard. Start services and restore the environment alongside planning when
those jobs are independent, and keep test execution independent of image builds.

```bash
# Install CI-esta at a compatible release version in the test environment.
export CI_TEST_RESOURCE_OBSERVABILITY=true
ci-esta-resources ci-esta-pytest run-local --shards 12 --log-dir shard-logs -- \
  bash deployment/scripts/ci/run_unit_test_shard.sh
```

`run-local` supplies each command's `GV_PYTEST_SHARD_INDEX` and `GV_PYTEST_SHARD_COUNT`.
On Linux it also sets `CI_ESTA_SHARD_CPU` to one CPU ID or a comma-separated pair. A shard
command that pins itself should use it, for example
`taskset --cpu-list "$CI_ESTA_SHARD_CPU" pytest ...`, and not derive a CPU from
the shard index: runner pods without a CPU limit see their whole node, so "the
first N CPUs" collide with a neighbouring pod. `run-local` samples per-CPU load
for a quarter of a second and prefers idle CPUs; with no spare CPU it wraps over
the allowed set in order. The
[2026-11-17 measurement](benchmarks/2026-11-17-shard-cpus.md) has the numbers.
Use pytest-selective's duration-balanced assignments inside each process. Always
run the completion gate against the planned global shard count; resource logs
and successful subprocess startup are not evidence that tests completed.

Adaptive CPU allocation is on by default. Keep the shard count chosen by test
impact. Five shards on an eight-vCPU runner can use three spare CPUs without
starting more pytest processes.

```bash
ci-esta-pytest plan --exact-files --shards 5 --output-dir splits --durations .test_durations
ci-esta-pytest run-local --shards 5 --log-dir shard-logs -- bash deployment/scripts/ci/run_unit_test_shard.sh
```

**To opt out**, add `--no-adaptive-cpus` to `run-local` before `--`. Use it if
your wrapper expects a single integer or the lane performs better with one CPU
per shard. The launcher advertises the assignment. Your wrapper applies it with
`taskset --cpu-list` or the affinity API used in the example.

`plan` writes estimated seconds per global shard to `ci-esta-cpu.json` beside the
manifests. Upload the whole directory when the pool runs on a different machine.
`run-local` reads `splits/ci-esta-cpu.json` automatically. For another plan directory, pass `--plan-dir`; for another CPU plan,
point `run-local --cpu-plan` at that file. Without the default file, shards have
equal priority. A malformed plan or a missing explicit file leaves single CPU
assignments in place. For exact-file plans, repeat `--parallel-path tests/test_example.py`
to rank only measured files that benefit from parallel work.

The launcher places the primary CPUs first, then gives at most one extra idle
CPU to each shard in descending order of positive weight within the local pool.
It checks process affinity and Linux CPU quotas. Use `--cpu-budget` to cap the
pool further, especially on a shared node. Compare the slowest shard and the
whole pool on the same selection. Extra CPUs can help subprocesses and native
threads while a serial test may see no benefit.

The planner packs whole files by duration and does not know the lane's `-m`
filter. A shard can therefore receive only files that filter deselects, for
example files marked for a separate real-worker or smoke lane. pytest exits 5
for that shard, and `run-local` fails on any nonzero exit. Lanes that filter by
marker or keyword should load the completion plugin with
`--completion-accept-all-deselected`. It turns exit 5 into 0 only when the
session ran to completion, collected at least one test and deselected all of
them. A shard that collected nothing still exits 5, so an empty or wrong
manifest still fails.

`run-local` prints each shard's result as it finishes. Every 60 seconds it also
prints the log tail of shards still running, so a blocked first shard cannot hide
other results or watchdog traces before a job timeout. Tune this interval with
`--progress-interval-seconds`; full logs remain in `--log-dir`.

## Pools across standard or larger runners

The same planner supports sharding inside one runner and distributing shards
across several runners. Runner capacity does not change which tests are selected.

| Layout | Global shards | Shards per runner | Runner jobs |
| --- | ---: | ---: | ---: |
| One larger runner | 16 | 16 | 1 |
| Several standard runners | 16 | 2 | 8 |
| Several larger runners | 55 | 16 | 4 |

Set the consumer's `runs-on` to its provisioned runner label, and choose the
per-runner process count from measurements. A 16-vCPU runner does not imply that
16 processes is always optimal. Keep the global shard count bounded by the
consumer's intended runner budget; 64 shards at two per runner requests 32 jobs,
which can add substantial queue and repeated setup time.

Public repositories receive free standard GitHub-hosted runner time. Larger
runners are billed for both public and private repositories and do not use
included minutes. See [GitHub's larger-runner billing rules](https://docs.github.com/en/actions/concepts/runners/larger-runners#billing).

An organization's larger runners live in runner groups, and a group can refuse
public repositories. A job requesting such a label then waits for a runner that
never comes. Check before benchmarking, with organization-admin read access:

```bash
gh api orgs/ORG/actions/runner-groups \
  --jq '.runner_groups[] | {name, visibility, allows_public_repositories}'
# GitHub-hosted larger runners: the label is the runner's name
gh api orgs/ORG/actions/hosted-runners --jq '.runners[] | {name, runner_group_id}'
```

If the group holding the label has `allows_public_repositories: false` (or a
`selected` visibility that excludes the repository), leave larger-runner layouts
unmeasured and say so. Changing the group is an organization setting for its
owners; do not change it as part of a CI change. Compare standard-runner layouts
instead.

Plan bounded, consecutive ranges once, then execute the returned assignment:

```bash
ci-esta-pytest pools --shards 55 --shards-per-runner 2 --github-output "$GITHUB_OUTPUT"
```

For a planning job without application dependencies, use the composite action
`plan-runner-pools` at a compatible release version with inputs
`shards` and `shards-per-runner`. It exposes the same outputs as the CLI.

The `pools` output is a JSON array suitable for a matrix's `pool` axis. Each object
contains a stable string `id`, `shard_count`, `first_shard` and `last_shard`. The
`count` output counts runners. The last pool may be smaller. Each global shard
appears exactly once, including when fewer shards exist than a runner's capacity.

```yaml
strategy:
  fail-fast: false
  matrix:
    pool: ${{ fromJSON(needs.plan.outputs.pools) }}
steps:
  # Consumer checkout, environment and service setup go here.
  - name: Execute this pool
    env:
      SHARDS: ${{ matrix.pool.shard_count }}
      FIRST: ${{ matrix.pool.first_shard }}
      LAST: ${{ matrix.pool.last_shard }}
    run: >-
      ci-esta-pytest run-local --shards "$SHARDS"
      --first-shard "$FIRST" --last-shard "$LAST" --log-dir shard-logs --
      bash deployment/scripts/ci/run_unit_test_shard.sh
```

Use `matrix.pool.id` for job/artifact/output identities. Pass the same range to the
pool completion gate and retain the aggregate check covering every planned pool.
Do not recompute ranges in another shell step. Runner labels, concurrency limits,
service credentials, costs and application fixtures remain consumer-owned.

## Resource and pytest diagnostics

`ci-esta-resources COMMAND ...` is Linux-only. With
`CI_TEST_RESOURCE_OBSERVABILITY=true`, it reports CPU capacity, cgroup limits and
counters, load, top processes, optional Docker stats, and `/usr/bin/time -v`.
`CI_TEST_RESOURCE_OBSERVABILITY_INTERVAL_SECONDS` defaults to 20. Without opt-in
it directly executes the command. It preserves exit status and forwards
termination to the command group while cleaning up the resource monitor.

Enable pytest progress dumps explicitly:

```bash
PYTEST_HANG_WATCHDOG_SECONDS=90 PYTEST_POST_SESSION_GRACE_SECONDS=15 \
  python -m pytest -p ci_esta.testing.pytest_watchdog
```

The daemon watchdog dumps thread names and stacks after a progress deadline. A
mid-test timeout only diagnoses. After session finish, a leaked non-daemon thread
cannot hold the process indefinitely: the watchdog exits with the session's current
status, including failures added by late hooks. Use this only in standalone CI
pytest processes, not embedded `pytest.main()` calls. Application executor cleanup
still belongs in the consumer's shutdown hooks. Zero timeout disables the plugin.

## Source-tree and workflow rules

Use [import-linter](https://import-linter.readthedocs.io/en/stable/contract_types/)
for normal forbidden-import, layer and independence contracts. CI-esta uses its
standard forbidden contracts to keep generic diagnostics independent of pytest
and shard assignments independent of execution. Backend already uses import-linter
for its module contracts. Neither needs another implementation of those rules.

Keep CI-esta's recursive filesystem boundary checker where a project also needs
paired test/source trees, nested common scopes, namespace-directory discovery,
conftest exceptions or importer-specific privileges. An import-linter graph is
not automatically equivalent: during migration it did not discover AI's nested
`gv.ai.common` namespace beneath regular packages. Do not delete that checker
until a real package graph and the existing violation corpus prove equivalence.

Use actionlint for workflow syntax, expressions, action inputs and runner-label
validation. Keep completion/evidence gates and repository-specific policy checks:
valid YAML cannot prove that every required test actually ran.

## Bun capacity and validated revisions

`report-bun-tests` accepts optional `cpuCount`, `workers` and `runnerLabel` in
execution evidence. The report shows the observed CPU count and configured worker
limit above its collapsed sections. A worker limit is not measured occupancy.
Custom runner labels require a `runner-sku-rates-json` mapping to a catalog SKU,
for example `{"runner_label":"16vcpu-runner","sku":"linux_16_core"}`.
The catalog supplies the list price; estimates exclude account discounts.

Non-pytest adopters can use `resolve-incremental-pr-base` with
`validation-evidence: 'true'` and `evidence-step-name` to require a successful
completion marker in the named evidence job. Place that marker after every
required check and execution-inventory validation. A newer failed, cancelled,
timed-out or unverifiable validation retains the fallback base. This mode does
not use the ancestry index-lag fallback, which could miss newer failed proof.
When `reused` is false, callers requiring a validated baseline must run a full
checkpoint. Follow the [tested-tree policy and setup](test-selection-policy.md#which-git-identity-was-actually-tested)
for PR-head versus synthetic-merge comparisons, parent validation and main reverts.
Keep explicit full checkpoints and invalidate completion markers when the execution
contract changes.

## CPU allocation in the CI report

CI-esta reports reserved core-seconds for completed jobs even without a CPU metrics
endpoint. It uses the caller's `allocated_cores` for custom labels, and GitHub's
published sizes for recognized standard Linux and Windows labels when repository
visibility is known. The single-core Ubuntu runner has the same size in both cases.
Usage and unused CPU stay unknown until the collector has measured CPU samples.
See [GitHub-hosted runner specifications](https://docs.github.com/en/actions/reference/runners/github-hosted-runners).

For CPU coverage across setup, payload and cleanup, place this action first in a
GitHub-hosted Linux job. It reads the assigned VM's cumulative CPU counter when
the step runs and again in its post-job hook. On `ubuntu-slim`, it reads the
container's CPU counter only when the mount belongs to the job's own cgroup.
The reporter requires that container-specific measurement for slim workers.

```yaml
- name: Measure runner CPU
  uses: gigaverse-app/ci-esta/actions/measure-runner-cpu@v1
```

The reporter recognizes this step name and the default name when `name` is omitted.
For a custom display name, include it in `runner-cpu-log-steps`. The time before the first reading and after cleanup remains
unknown. An absent cleanup reading leaves whole-job usage unknown. The two
readings provide total CPU time. Add a sampled command when you also need peak
concurrency. When both sources exist, the report uses the larger measured
coverage for totals and keeps the peak from sampled commands. The repository
supplies its own pool metadata for custom labels.

On a dedicated GitHub-hosted Linux VM, the report can reuse CPU samples already emitted
by `ci-esta-resources`. Set `CI_TEST_RESOURCE_OBSERVABILITY=true` in the measured step.
Pass its exact step name in `runner-cpu-log-steps` on the reporting action or reusable
workflow, one name per line. For larger hosted runners, map the label to its Linux
GitHub SKU and core count. For example, a report can declare

```yaml
runner-cpu-log-steps: |
  Run concurrent pytest shards
```

The wrapper measures the root cgroup of the dedicated VM. Use these steps only when
that cgroup covers the whole VM. The report reads the matching job log after completion.
It counts observed intervals within the named step. Setup and other steps remain unknown.
Uninstrumented jobs, shared single-core containers and unavailable logs contribute no log
samples. The reporting limit is 16 MiB per log.

For ephemeral Kubernetes runners, run the report where it can reach a trusted Prometheus
server. Set `runner-prometheus-url` and `runner-namespace` on the reporting action or
reusable report workflow. The reusable workflow accepts `reporter-runner` for this purpose.
In `runner-sku-rates-json`, set `allocated_cores` for each measured label to the CPU
reservation configured on that pool. Keep this value in sync when resizing a pool.
A runner label containing “8” can represent a pod requesting six cores.

The collector matches the exact GitHub runner name to the pod in that namespace.
It reads the cumulative cAdvisor CPU counter of the Linux systemd pod cgroup, including
Docker sidecars. It interpolates at job boundaries between scrapes at most 75 seconds
apart. Missing edges, long gaps, counter resets and ambiguous series contribute no
measured seconds. Use a dedicated namespace with unique, single-use runner names.

The sticky ranks jobs from all attempts by unused measured core-seconds. Compare coverage,
observed peak cores and gate latency before changing a runner size. The JSON retains job
IDs and per-job evidence. Each published Prometheus snapshot also contains
`ci_runner_cpu_{allocated,covered,used,unused}_core_seconds` by configured pool.
These gauges describe the reported run, including retries. For exact cross-run totals,
deduplicate JSON reports by run and job ID. A periodic sum of scraped snapshot gauges
would count the same run repeatedly. With incomplete coverage, subtract CPU usage only
from the covered reservation. Negative values mean the pod burst above its request.
Time spent waiting for assignment and idle fleet capacity between jobs have separate costs.

### Accounting for a separately dispatched worker

A coordinator can include a worker in runner-time, price and CPU totals by
emitting a successful step named `CI worker run <worker-run-id>`. Give the
worker the GitHub run title `CI worker for run <parent-run-id> attempt <parent-attempt>`.
The reporter checks both identities, the repository, the dispatch event and
the commit. It reads the original worker attempt, including jobs that acquired
a runner before cancellation. Rerun the parent to create a fresh dispatch.

The parent keeps its own required gates and critical path. The JSON billing
rows retain the worker's original job ID, source run ID and attempt, alongside
the parent attempt. The current attempt also includes the worker's measured cache
and execution artifacts under their original identities. The coordinator also consumes capacity while it waits.
Configure the reporter to reach the metrics source for both sets of runners.
