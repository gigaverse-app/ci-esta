---
title: Adopt CI-esta, one measured improvement at a time
description: A staged tutorial and completion checklist covering reporting, selection, setup, timing retention, execution, evidence reuse, diagnostics and specialist tools.
---

# Adopt CI-esta, one measured improvement at a time

Try CI-esta on one workflow you regularly wait for. It’s free, runs on your existing runners, and your coding agent can prepare the setup for review. Paste this into your agent:

```text
Set up CI-esta in this repository. Fetch https://ci-esta.readthedocs.io/en/latest/agent-setup.md and follow it.
```

See the [selection and evidence policy](../test-selection-policy.md) for the scenario map, tested Git identities, reruns and Python/JavaScript setup.

Start with one workflow and its required gate. Affected-test selection is integral
and enabled by default, using Bun's native selection or pytest-selective. Optional
support lets the consumer explicitly opt out; agents must not silently omit it.

For **full adoption**, track and verify selection, lane planning, validated result
reuse, measured setup/cache, learned scheduling, strict gates, PR reporting,
telemetry and full checkpoints. Specialist actions need not be installed when they
do not apply. Mark each applicable capability configured and live-verified, or
identify the concrete blocker. Deferral requires agreement on the reduced scope.
Reporting and caching alone do not complete full adoption. Fix shared adapter gaps
upstream rather than introducing a parallel consumer implementation.

Use [portable reader-owned declarations](../dependency-declarations.md) for
dependencies imports cannot express, including non-Python projects. The same
pytest-selective format and lightweight parser serve each language adapter;
manual reader hashes are not part of the default onboarding path.

This tutorial gives the order, acceptance checks and rollback choices. Linked
recipes own the complete configurations. Use the
[pytest-selective checklist](https://github.com/gigaverse-app/pytest-selective/blob/main/docs/tutorials/adoption-checklist.md)
for dependency declarations, local development and selection health.

## 1. Record a useful baseline

First inspect what the repository already wires:

```bash
uvx --from ci-esta ci-esta adoption --root .
uvx --from ci-esta ci-esta adoption --root . --json > adoption.json
```

These commands use a separate tool environment; no application dependency is
needed. The command follows local composite actions and reusable workflows. It suggests
reporting, selection, shared checkpoint defaults and timing-feedback gaps with
source paths, and names [waste that the workflow file shows](../workflow-waste.md). It never modifies files, enables retention or fails CI for optional
advice. `--ignore SUGGESTION_ID` suppresses a whole kind of advice for one run.
To keep a reviewed decision with the repository, record it in
`.github/ci-esta-reviewed.yaml`; the report then lists it under *Reviewed* with
your reason instead of as open advice:

```yaml
reviewed:
  - suggestion: gate-indirect                       # the suggestion id
    evidence: .github/workflows/perf-device-run.yml # one of its evidence paths
    match: "gate 'Publish KeepSnappy result'"       # optional: text the advice must contain
    reason: Reports only the KeepSnappy measurement and is not green when nothing was measured.
```

Every entry needs a `reason`, and unknown keys are rejected. An entry whose
finding is no longer reported is listed as stale, so delete it. Record a decision
only after checking the evidence: a gate-indirect finding is a real gap when the
gate can pass after its hidden prerequisite failed. Remote workflows and arbitrary scripts
remain explicit inspection limits. A configured action is not evidence of a
successful run, compatible timing lanes or measured savings.

Install CI-esta in a separate tool environment, or use its hosted reporting
action. Actions do not require adding CI-esta to your application's dependencies.
For local reporting, set an authorized read token in `GH_TOKEN` or `GITHUB_TOKEN`.
Replace the uppercase values and exact gate name below:

```bash
ci-esta report --repository OWNER/REPO --run-id RUN_ID --run-attempt 1 \
  --commit-sha SOURCE_HEAD_SHA --gate 'Validation gate' --critical-path \
  --output-dir ci-esta-report
ci-esta render ci-esta-report/ci-observability.json \
  --markdown report.md --prometheus report.prom
```

- [ ] List the exact required checks, test commands, services and coverage contracts.
- [ ] Confirm the report's source run, attempt, checkout identity and gate selectors.
- [ ] Record gate elapsed time, summed runner-seconds, slowest steps and cancelled work.
- [ ] Inspect missing topology, collection errors and unavailable rates before interpreting estimates.
- [ ] Add the [completed-run observer](../quickstart.md#report-a-completed-workflow)
  outside the required validation dependency chain. Keep it summary-only unless
  PR comments are wanted; measure observer overhead separately.

**Done when:** you can name the blocking cost and show the source evidence.
Reporting-only work is complete only when reporting was the requested scope. It is not full adoption.

### Keep one tested revision across jobs

Splitting a job can silently split its source identity. For example, inventory
collection might use `github.event.pull_request.head.sha` while a new reporting
job uses `github.sha`, which is normally the synthetic merge commit on a
`pull_request` event. Each checkout succeeds, but the report correctly rejects
an inventory from different code. This occurred in
[gigaverse-ai #3420](https://github.com/gigaverse-app/gigaverse-ai/pull/3420).

Choose whether this workflow tests the PR head or the merge commit, then resolve
that choice to an immutable SHA once. Reuse an existing source-revision job output
where available. If the workflow accepts a branch override, resolve it in that
job too; checking out the branch independently in later jobs can observe a newer
commit. Have tests, inventory collection, replay preparation and reporting consume
the same resolved output. A selection base is a comparison input, not the tested
revision. A trusted `workflow_run` publisher must instead obtain the source run's
identity through its existing verification boundary, not trust a PR's manifest.

Before and after moving work between jobs:

- [ ] Trace every artifact from its producer to its readers, including reports
  outside the required validation gate.
- [ ] Exercise PR-head and merge-testing policies with deliberately different
  SHAs. Also check explicit branch overrides and push/scheduled runs.
- [ ] Verify a matching inventory is accepted and a mismatched inventory stays
  unavailable with an actionable explanation. Keep the original evidence intact.
- [ ] Inspect the final reporting job and its output, not only the test gate.

Use pytest-obligation's
[separate-job inventory recipe](https://github.com/gigaverse-app/pytest-obligation/blob/main/package/docs/github-action-report.md#collect-and-report-in-separate-jobs)
when wiring its collector and reporter. This is an integration contract; adding a
new checkout wrapper is unnecessary when one resolved revision already exists.

## 2. Skip unaffected work before provisioning it

Use [whole-lane selection](https://github.com/gigaverse-app/pytest-selective/blob/main/docs/ci.md#select-whole-ci-lanes)
when a suite must retain complete coverage or conformance evidence. Use file
selection for ordinary suites that support partial collection. Keep unrelated
type checking, CI lint and security admission independently selectable.

- [ ] Declare source, tests, locks, collection policy, runtime reads, execution
  workflows, called actions, generated inputs and external pins.
- [ ] Fetch enough Git history; choose a base covering the complete change set.
- [ ] Prove that unreferenced docs run zero tests, while source, fixture, lock and
  execution-workflow changes retain the appropriate work.
- [ ] Exercise missing history, invalid configuration and an explicit full override.
- [ ] Keep the planner required. A successful empty plan skips pytest; a failed
  planner must not create a green empty route.
- [ ] Keep full scheduled/manual checkpoints and existing conformance validators.

The selector's `full: auto` default supplies checkpoints for manual,
scheduled and release events, and `test:full`; ordinary PRs, pushes and their reruns
remain selective. `base` defaults to the PR base or push's previous commit. Keep an
explicit base for validated incremental evidence and an explicit `full` override
for coverage or manual experiments. Consume `test_roots_json` for file plans so
paths survive job boundaries without shell splitting. Verify your selected
action revision supports these defaults before deleting older expressions.

Follow [selected gates](../selected-gates.md), then validate the finished wiring:

```bash
ci-esta check-workflow --workflow .github/workflows/ci.yml \
  --lanes .github/test-lanes.json
```

Run it in CI too, so job conditions, the gate's `lane-jobs` and the lane file cannot
drift apart. Without `--lanes`, or with a lane file that extends the workflow, it checks
against the lanes `plan-work` infers. It expects one aggregate job that uses the shared
`validation-gate` action, with every other job in that workflow behind it. That job is
named `Validation gate` by default; if the repository already requires an aggregate job
under another name, keep the name and pass it with `--gate 'Its exact name'`. Put a
deliberately non-blocking check, such as an optional plugin suite, in its own
workflow with `paths:` filters instead. Observe runs with the reusable
`report.yml@v1` and the same gate name.

Then open a documentation-only probe PR and read which jobs executed. Only planning,
cheap lint and link checks, the documentation build and the gate should run. A build,
install smoke or routing-test job outside any lane, or a lane input that also matches
READMEs, still starts runners. The
[documentation-only audit](https://pytest-selective.readthedocs.io/en/latest/docs/tutorials/skip-unrelated-ci/#audit-what-a-documentation-only-pull-request-still-runs) lists the traps found across the gigaverse-app adopters.

**Done when:** real Git-change controls exercise both admission and the required
gate. **Rollback:** force full selection while repairing declarations; do not
consume an old plan after a failed command.

## 3. Remove repeated setup that the measurements identify

Follow [environment caching](../environment-cache.md). Start with uv's download
cache and locked synchronization. Compare a complete environment restore only
if installation still dominates.

- [ ] Match Python and uv versions to the project's actual toolchain requirements.
- [ ] Include all groups/extras, workspace manifests, platform and ABI variants in identity.
- [ ] Verify cold setup, a warm restore, a changed lock and an unusable cached interpreter.
- [ ] Confirm locked synchronization still runs after restore.
- [ ] Measure restore and save time as well as installation time.
- [ ] Use `cache-environment: false` if archive overhead loses to reconstruction.

**Done when:** a successful equivalent workload saves useful time, with the same
installed environment. A cache hit alone is not evidence of improvement.

## 4. Close the timing and execution loop

Re-run what failed first. Once selection runs, wire
[failed-first](../failed-first.md): `resolve-previous-failures` reads the previous failed run's
JUnit and the runner re-checks those files before everything else, even when the next push does
not reach them. A still-red PR answers from one small batch. `ci-esta adoption` reports
`failed-first` until it is wired; record an opt-out with its reason in
`.github/ci-esta-reviewed.yaml`.


Begin with the existing pytest/xdist arrangement. Use the
[executable timing tutorial](../learned-test-timings.md#cli-and-runnable-tutorial)
before wiring retained history or adding runner jobs:

```bash
# In a CI-esta checkout with uv sync --locked completed:
uv run python examples/timing-history/run.py
```

Then adapt the [complete sharding workflow](../../examples/pytest-shards/workflow.yml).

- [ ] Choose one timing key per OS, Python version, service and fixed marker lane.
- [ ] Opt in with `history-key`; keep replacement behavior if retention is unnecessary.
- [ ] Default shared learning to the [last green merged PR validation](../merged-pr-evidence.md),
  by upgrading the pytest package and existing timing actions. Automatic restore needs no collector
  workflow; use one for custom gate/shard contracts. Verify a hosted merged-source restore before
  removing tests whose remaining main-push purpose is learning.
- [ ] Validate every expected shard before declaring `complete-files: 'true'`.
  Whole-file partial runs are supported; ad hoc case filtering cannot replace a file's cost.
- [ ] Restore once before planning. Pass the exact plan or frozen duration input
  to all workers, including workers on different runners.
- [ ] Keep unknown-file fallback and current inventory authoritative.
- [ ] Isolate databases, queues, ports and temporary paths before adding concurrency.
- [ ] Verify every selected file occurs exactly once, including the final short pool.
- [ ] Preserve failing, interrupted and unexpectedly empty shard outcomes.
- [ ] Verify partial updates, stale reports, old-workflow reruns and concurrent
  writers using the [local and hosted examples](../learned-test-timings.md).
- [ ] Compare runner startup, slowest shard and total runner-seconds across candidate pool sizes.

**Done when:** the complete workload still passes and measured scheduling improves.
**Rollback:** remove the history key and restore step, or choose a new key to reset.
Use `history-publish: 'false'` for a read/compute-only rollout; adjust download
budget, artifact lifetime, trusted branch or strict restoration only as needed.
The 14-day removed-file grace is separate from artifact retention.

## 5. Reuse completed work only after admission is trustworthy

Use [receipt-based reuse](../evidence-reuse.md) when repeating an already
validated job is a measured cost. Use whole-tree identity: it is the finished setup
for most repositories, not a first step
([why](../evidence-reuse.md#use-the-whole-tree-and-usually-stop-there)). Different
runtime choices need different `execution-context` values.

- [ ] Place the receipt after every required test and evidence validator.
- [ ] Demonstrate reuse of a matching successful lane.
- [ ] Demonstrate execution after changed inputs, missing/stale proof, a newer
  contradictory failure, a fork, and an explicit full/rerun request.
- [ ] Keep planner failure and unexpectedly skipped prerequisites fatal to the gate.
- [ ] Resolve `path-list-gap`, `coarse-lane-inputs`, `overbroad-global-inputs`, and
  `per-lane-receipt-mismatch` (`ci-esta check-repo --root . --strict` and `ci-esta doctor --root .`):
  a check must not be skipped by a list that forgot a file it runs, and multi-lane reuse should use
  per-lane `lanes-config` + plural `receipts` verified with `ci-esta replay --strict`.
- [ ] Keep scheduled full runs for changing external state that Git cannot describe.

**Done when:** both reuse and negative execution controls run through the real
workflow. **Rollback:** remove the reuse admission and execute the lane normally.
Timing manifests, duration estimates and selection plans are never completion receipts.

## 6. Select remaining capabilities by the problem they solve

Every current public action is mapped below. Names link through the
[complete action reference](../actions.md); read the selected action's inputs
before copying it. Most rows are alternatives or specialist additions, not
mandatory installation steps.

| Problem / acceptance check | Actions | Recipe |
| --- | --- | --- |
| Understand time and critical paths; confirm source identities | `ci-observability`, `ci-observability-enrichment` | [Reports](../github-actions-observability.md), [measured impact](../measured-impact.md) |
| Export metrics or shard intervals; confirm destination and source identity | `publish-prometheus-snapshot`, `publish-shard-measurements` | [Runner diagnostics](../runners-and-diagnostics.md), [report integration](../integrations.md) |
| Collect complete changes once; test renames, deletions and incomplete history | `collect-pr-changes`, `collect-pytest-changes`, `collect-ci-changes` | [Selection and gates](../selected-gates.md) |
| Reject stale reruns and superseded work; preserve deliberate full runs | `current-pr-head`, `cancel-obsolete-pr-runs` | [Critical-path optimizations](../critical-path-optimizations.md) |
| Choose test/type-check scope; validate changed-input and full fallbacks | `test-impact`, `typecheck-scope`, `pytest-expansion` | [Selector checklist](https://github.com/gigaverse-app/pytest-selective/blob/main/docs/tutorials/adoption-checklist.md) |
| Install efficiently; validate exact identity and broken-cache repair | `setup-cached-uv`, `setup-python-uv`, `native-windows-git` | [Environment cache](../environment-cache.md), [platform tuning](../critical-path-optimizations.md) |
| Retain costs and partition current tests; verify partial/stale/concurrent updates | `restore-test-timings`, `learn-test-timings`, `plan-pytest-shards`, `plan-runner-pools` | [Timing tutorial](../learned-test-timings.md) |
| Aggregate exact artifacts and retain coverage policy; fail on missing shards | `pytest-timings`, `verify-pytest-completion`, `coverage-policy` | [Sharding example](../../examples/pytest-shards/workflow.yml), [runner guide](../runners-and-diagnostics.md) |
| Replay previously failing whole files; retain unresolved failures | `pytest-failure-canary`, `pytest-canary-pr-state` | [Action contracts](../actions.md), [Python tuning](../python-ci-tuning.md) |
| Reuse successful evidence or a proven scan base; verify negative controls | `resolve-lane-evidence`, `resolve-pytest-evidence`, `resolve-incremental-pr-base`, `validation-gate` | [Reuse policy](../evidence-reuse.md) |
| Admit and run security checks without weakening their failure policy | `resolve-security-trigger`, `semgrep-scan`, `semgrep-scan-ci-code`, `trivy-scan-ci-code`, `trivy-scan-image` | [Non-Python and security integrations](../non-python.md), [action contracts](../actions.md) |
| Validate workflow/action/shell changes; prove invalid inputs fail | `lint-ci-code` | [Workflow and source rules](../runners-and-diagnostics.md#source-tree-and-workflow-rules) |
| Use PostgreSQL tools matching the service; verify isolated test DB behavior | `postgres-client` | [PostgreSQL setup](../postgres-client.md) |
| Reuse a matching immutable image; test changed-build-input misses | `reuse-ecr-image` | [Image action contract](../../actions/reuse-ecr-image/action.yml) |
| Select actual Bun tests or report an existing runner; preserve repository discovery | `run-bun-tests`, `report-bun-tests` | [Bun tutorial](../bun-test-selection.md) |

For each adopted row, record the workflow/job, input assumptions, exercised
success and failure controls, measured result, opt-out and maintainer. Mark
unneeded rows explicitly so future maintainers know they were considered.

## 7. Use supported commands instead of copying helper scripts

| Surface | Purpose and adoption boundary |
| --- | --- |
| `ci-esta adoption`, `report`, `render`, `check-workflow` | Read-only adoption inventory, reporting, offline rendering and gate-wiring checks; use the commands above. |
| `ci-esta-pytest learn`, `history`, `plan`, `pools`, `run-local` | The timing-to-execution loop; use the [timing](../learned-test-timings.md) and [pool](../runners-and-diagnostics.md) recipes. |
| `ci-esta-pytest merge`, `junit`, `coverage` | Existing duration-manifest aggregation, JUnit summaries and coverage validation. `merge` is not chronological history retention. |
| `ci-esta-pytest slow` | Read-only list of the slowest tests and repeated setup from recorded times. It proves no test unnecessary; use the [test review guide](../test-review.md). |
| `ci-esta-pytest canary`, `canary-run` | Plan and execute bounded previous-failure files; inspect `--help` and preserve the full selected inventory. |
| `ci-esta-resources`; `ci_esta.testing.pytest_watchdog` | Opt-in Linux resource reports and pytest progress/thread diagnostics; verify original exit status and cleanup. See [diagnostics](../runners-and-diagnostics.md#resource-and-pytest-diagnostics). |
| `ci-esta-postgres-clone` | Clone disposable test databases for isolated workers. Requires the `postgres` extra; replaces worker databases. Follow the [database recipe](../critical-path-optimizations.md#parallel-django-tests-without-repeating-migrations). |
| `ci-esta-enrich` | Adapt supported consumer evidence into the shared report; inspect its subcommands and [integrations](../integrations.md). Repository-specific adapters are not universal discovery. |
| `ci-esta-image` | Specialist uv dependency layers, image digest, sanitization, disposable pull and node-observation probes. Inspect `--help`; Docker/Kubernetes access and explicit disposable targets are caller-owned. These are not baseline adoption commands. |
| `ci-esta-drill` | Live mutation/PR drills for the built-in Gigaverse consumer profiles. It creates or changes remote test resources; do not run it as a generic read-only audit. See the [implementation contract](../../src/ci_esta/drill.py). |
| `examples/timing-history/run.py`, `examples/pytest-shards/run_shard.py` | Executable learning example and a small exact-file runner to adapt to your isolation requirements. |
| `scripts/ci/environment_cache.py`, `coverage-policy.cjs`, `record_measurement.py` | Implementation helpers owned by setup, coverage and measurement actions. Invoke the owning action instead of vendoring these files. |
| `scripts/ci/github_script_surface.py`, `pytest_selective_requirement.py` | Internal CI extraction/dependency helpers; no separate adopter installation. |
| `scripts/render_brand.py`, `render_sticky_banners.py`; `documentation/*.py` | Toolkit artwork, documentation publishing and validation tooling; maintainers use them, consumer CI does not need them. |

Use [import-linter and the additional filesystem guards](../runners-and-diagnostics.md#source-tree-and-workflow-rules)
for architectural contracts when relevant. Treat test inventory, dependency
graphs and partitioning as pytest-selective's contracts rather than implementing
another selector in a consumer script.

For new projects, prefer `setup-cached-uv` with explicit groups. The simpler
`setup-python-uv` installs **all** dependency groups; use it only when that is
your intended development environment. `github_script_surface.py` is a
compatibility entry point for the Octokit contract recorder, not a required
consumer script.

## 8. Prove the benefit and hand it over

- [ ] Run successful selected/full controls on the same head and tested checkout;
  preserve test arguments, environment and required gate names.
- [ ] Compare cold/warm cache conditions separately. Include planning, services,
  artifacts, reporting and cancelled attempts in the appropriate cost totals.
- [ ] Record elapsed seconds, summed runner-seconds and repeated samples before
  claiming a stable improvement. File-count reduction is not a time saving.
- [ ] Link the raw runs, exact tool revisions, preserved correctness checks and
  rollback in the adoption PR. Use the [measurement recipe](../measured-impact.md).
- [ ] Verify the no-change, documentation-only, source, shared fixture, dependency,
  workflow, missing-history and explicit-full routes after integration.
- [ ] Update the [portable skill](../../skills/ci-esta/SKILL.md) installed by your team
  separately from Actions and Python dependencies.

Moving `@v1` actions receive compatible published action updates. Immutable pins
and installed packages need explicit updates; local skills need refreshes too.
Installing a newer release does not enable optional retention, reuse, comments,
external metrics or new workflow jobs. Keep those choices visible in configuration.


## Reuse Python dependencies across BuildKit images

Use `ci-esta-image uv-layers` when multiple services share a locked uv project and
you want independent Docker layers. Keep your own Dockerfile, installer, registry
policy, and final frozen environment check. The planner needs Python 3.11+. Its
`partition` function also needs `packaging` in the export stage.

Define the optional layers in a TOML file. Map a stable output name to a uv group.
Use `@layer@` for stage names and `@group@` for stable requirement filenames, cache mounts and installer arguments. Renaming a stage then preserves the inputs to its expensive install. The first selected layer containing a distribution owns it. Unassigned packages
go to the automatic `service` layer. Use an empty `[layers]` table to keep only
the remainder above the base. Reserve names used by other build stages.

```toml
reserved = ["base", "tools"]

[layers]
language = "nlp"
media = "video"

[templates]
build = '''
FROM tools AS @layer@-builder
COPY --from=exports /req/@group@.txt /req/input.txt
RUN install-overlay /req/input.txt /payload
'''
runtime = 'COPY --link --from=@layer@-builder /payload/ /app/.venv/'
```

In your Dockerfile put matching `# ci-esta:begin build` and `# ci-esta:end build`
lines at the builder insertion point. Repeat for `runtime` at the final assembly
point. A separate verification block can copy the same overlays without
`--link` before checking the complete environment.

```bash
ci-esta-image uv-layers layers.toml Dockerfile --freeze
python ci_esta_uv_layers.py layers.toml Dockerfile --check
```

Commit the Dockerfile and the frozen standalone module alongside the configuration.
After changing the mapping run the second command without `--check`. Refresh the
module with the first command when upgrading CI-esta. Normal builds need no
CI-esta install or repository access for the planner.

In the target-platform export stage, use the frozen module as follows. The caller's
`export` function must return frozen uv requirements text for a comma-separated
group selection, including base dependencies, without headers or annotations.
Pass only optional groups in `selected`. Keep the same project and exclusions for
all exports. The caller provides the output directory and the installer.

```python
from ci_esta_uv_layers import partition, read_layers

for name, text in partition(base_text, selected, read_layers(config), export).items():
    (output / f"{name}.txt").write_text(text)
```

Here `install-overlay` represents your installer. Use `uv pip install --no-deps`
with the selected requirements, keep interpreter paths identical, skip empty
exports, and verify the combined environment using `uv sync --frozen --check`
with the original selection. Give concurrent writers separate cache mounts.
Cross-builder hits depend on importing matching trusted cache records.
