# Adopt CI-esta with affected-test selection

Try CI-esta on one workflow you regularly wait for. It’s free, runs on your existing runners, and your coding agent can prepare the setup for review. Paste this into your agent:

```text
Set up CI-esta in this repository. Fetch https://ci-esta.readthedocs.io/en/latest/agent-setup.md and follow it.
```


Affected-test selection is part of the default adoption path. Full adoption means all applicable capabilities in the [adoption checklist](tutorials/adoption-checklist.md), including validated reuse, learned scheduling, PR reports and telemetry. Reporting-only setup is a narrower scope.

See the [selection and evidence policy](test-selection-policy.md) for the scenario map, tested Git identities, reruns and Python/JavaScript setup.

For a staged rollout across the toolkit, use the
[adoption checklist](tutorials/adoption-checklist.md).

Start with a report if you do not know the bottleneck. If repeated dependency
installation is already the problem, replace those setup steps directly. Use
[the public action version policy](actions.md#availability-and-pinning): the
root/short paths below use `@v1` for automatic compatible 1.x upgrades.
Keep `@v1` even if other actions are SHA-pinned; pin these to a SHA only when your
tooling rejects tags ([pinning policy](actions.md#availability-and-pinning)).

## Enable affected-test selection

Use [Bun native selection](bun-test-selection.md) or
[pytest-selective](https://github.com/gigaverse-app/pytest-selective) for ordinary
source changes. Preserve the original full test inventory, preloads, isolation,
coverage and contract tests. Keep manual and scheduled full checkpoints. A policy
that only skips documentation while every source edit runs everything is not the
default adoption path.

Verify a successful source-edit control that selects fewer files and a successful
full control on the same head. Record the selected identities and execution evidence;
global inputs, missing history and uncertain dependencies must still expand to full
execution. The [adoption checklist](tutorials/adoption-checklist.md) covers the remaining
capabilities and their acceptance checks. The reporting and caching recipes below
are components of that setup, not a replacement for it.

## Diagnose and scaffold in one command

Run `ci-esta doctor` in your repository to combine static adoption checks,
workflow bottlenecks (such as unguarded `services:` container startup or missing
`reuse-after-merge`), and optional measured run-history waste into one ranked
report:

```bash
ci-esta doctor --root .
ci-esta doctor --root . --repository OWNER/REPO --since 14d
ci-esta doctor --root . --history runs.jsonl --json
ci-esta doctor --root . --fail-on high --fail-on-stale-reviews
ci-esta check-repo --root . --strict
ci-esta replay --root . --history runs.jsonl --lanes-config .github/ci-lanes.json --strict
```

When `--repository` (live cached collection via `GH_TOKEN`) or `--history`
(JSONL saved by `ci-esta runs --runners --since 14d`) is provided, `doctor`
ranks measured avoidable waste first, followed by intra-job step bottlenecks
(`containers`, `setup_install`, `cache`, `build`, `tests`, plus queue time),
and static findings with the exact `ci-esta init` / `ci-esta add` fix commands.
Use `ci-esta check-repo --root .` locally before pushing or in CI to enforce
all static workflow-policy, permission, gate, and `lanes-config` contracts in
under a second. Before enabling per-lane reuse on a live workflow, run
`ci-esta replay --root . --history runs.jsonl --lanes-config .github/ci-lanes.json --strict`
to quantify counterfactual runner savings over real Git history and catch any
missing inputs that would have hidden a real historical failure.

Generate ready-to-use workflows and copy-paste snippets with `ci-esta init` or
its alias `ci-esta add <feature>`:

- `ci-esta init observer` — generates `.github/workflows/observe-ci.yml` with
  `workflow_run: types: [requested, completed]`, shared per-job `concurrency`
  (`cancel-in-progress: false`), and auto-detected `--workflow-name` and
  `--gate`. Defaults to `--sticky` (`post-sticky: 'true'` and
  `pull-requests: write`); pass `--no-sticky` for summary-only reporting
  (`post-sticky: 'false'` and `pull-requests: read`).
- `ci-esta add evidence-reuse` — prints a copy-paste per-lane YAML snippet for
  `resolve-lane-evidence@v1` using `lanes-config: .github/ci-lanes.json`, plural
  `outputs.receipts`, narrow `global_inputs` guidance, required read permissions,
  a properly YAML-quoted `PR evidence #...` ownership marker step, and the
  `ci-esta replay --strict` verification command. See
  [Lane selection vs. lane reuse](evidence-reuse.md#lane-selection-vs-lane-reuse)
  for how skipped lanes, rested lanes, and post-merge reuse differ on PR stickies.
- `ci-esta add lint-ci-code` — prints a `collect-ci-changes@v1` +
  `lint-ci-code@v1` job snippet.
- `ci-esta add measure-runner-cpu` — prints the `measure-runner-cpu@v1` step
  snippet.
- `ci-esta init weekly-checkpoint` — delegates directly to `ci-esta checkpoint`
  to generate `.github/workflows/weekly-checkpoint.yml`.
- `ci-esta init cargo` — generates `.github/workflows/rust-ci.yml` with
  `plan-work@v1` (`install-cargo-selective: 'true'`), scoped `check`,
  `run-cargo-tests@v1`, fail-open lane guards, `rust-toolchain.toml` detection,
  and `validation-gate@v1`.

All scaffold commands print to stdout by default (`--dry-run` behavior). Pass
`--write` (for standalone workflow features) or `--output PATH` to save to disk;
existing files are never overwritten unless `--force` is passed.

## Report a completed workflow

Save this as `.github/workflows/observe-ci.yml`. Change `CI` to the name of your
validation workflow and `Validation gate` to the exact name of the job your branch
protection requires. If that aggregate job already exists under another name, keep
its name; do not add or rename a gate just for reporting.

`workflow_run` starts a workflow only from the copy on the default branch, so the
observer runs once it is merged, never on the PR that adds it. Until then, measure
any completed run with the CLI, which produces the same report:

```bash
uv tool install --upgrade --refresh 'ci-esta[selection]>=1.11,<2'  # --refresh: see releases from the last minutes
ci-esta --version                                                   # confirm the release on PATH
export GH_TOKEN="$(gh auth token)"
ci-esta report --repository OWNER/REPO --run-id RUN_ID --gate 'Validation gate' \
  --critical-path --output-dir ci-esta-report
```

For selection-aware CLI reports (CI-esta 1.17.3+), pass the same artifact names
as the observer: `--work-selection-artifact ci-work-selection-1` for native Bun
or other provider-neutral decisions, `--lane-selection-artifact test-lane-selection`
for lane plans, and `--test-selection-artifact test-impact-explanation` for
pytest-selective explanations. Use the actual uploaded names and source attempt;
these flags do not infer executed tests or authorize reuse. The shared reporter
keeps the same artifact identity checks as the action. Without artifact inputs,
the CLI still reports timing and gates, but selection remains unavailable.

```yaml
name: CI report
on:
  workflow_run:
    workflows: [CI]
    types: [completed]
permissions:
  contents: read
  actions: read
  checks: read
  pull-requests: write
jobs:
  report:
    runs-on: ubuntu-latest
    steps:
      - uses: gigaverse-app/ci-esta/actions/ci-observability@v1
        with:
          github-token: ${{ github.token }}
          run-id: ${{ github.event.workflow_run.id }}
          run-attempt: ${{ github.event.workflow_run.run_attempt }}
          commit-sha: ${{ github.event.workflow_run.head_sha }}
          pull-request-number: ${{ format('{0}', github.event.workflow_run.pull_requests[0].number || '') }}
          required-gates-json: '[{"kind":"actions_job","job_name":"Validation gate"}]'
          analyze-critical-path: 'true'
          post-sticky: 'true'
      - uses: actions/upload-artifact@v7
        if: always()
        with:
          name: ci-report-${{ github.event.workflow_run.id }}-${{ github.event.workflow_run.run_attempt }}
          path: |
            ci-observability.json
            ci-observability.md
            ci-observability.prom
          if-no-files-found: error
```

There is no source checkout or application install in this observer. The action
installs its isolated reporter and reads the completed run as data. Keep the
observer outside your validation gate's dependencies. For summary-only reporting,
set `post-sticky: 'false'` and reduce `pull-requests` to `read`. Fork runs may not
provide a PR number; the summary and artifacts remain available.

Open the report on the next completed PR run. Check the named gate, source SHA,
collection status and slowest steps. Missing rate information leaves exact cost
unavailable. [Report fields and optional reusable workflow](github-actions-observability.md).

## Cache your Python environment

In your existing job, keep checkout, services and test arguments. Replace its
Python setup, uv setup and dependency installation with the middle step:

```yaml
name: Tests
on:
  pull_request:
  push:
    branches: [main]
jobs:
  tests:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: gigaverse-app/ci-esta/actions/setup-cached-uv@v1
        with:
          python-version: '3.12'
          sync-args: '--group test'
      - run: uv run --no-sync pytest
```

Use your Python version and actual dependency groups; omit `sync-args` if defaults
are right. The action always runs `uv sync --locked`, including after a cache hit.
It repairs unusable environments. Keep extra system-library/ABI inputs in
`cache-variant`. Compare cold and warm setup; if restoring the expanded environment
costs more than installing it, set `cache-environment: 'false'` and retain uv's
package cache. [Cache identity and recovery](environment-cache.md).

The action needs a committed `uv.lock`. A project without one (tox, nox or pip
requirements) keeps its existing setup steps; `astral-sh/setup-uv` with
`enable-cache: true`, or an existing cached-uv action, still caches downloads.

## Choose the next improvement from the report

```mermaid
flowchart TD
  accTitle: Choose the next CI improvement
  accDescr: Start from the report. If installing dependencies takes the time, cache the environment. If unaffected jobs run, select lanes. If the same code runs twice, reuse passing jobs. If one shard is slowest, balance shards. Measure again after each change.
  report["Read the report"] --> slow{"What takes the time?"}
  slow -->|"installing dependencies"| cache["Cache the environment"]
  slow -->|"jobs the change cannot affect"| lanes["Select lanes and tests"]
  slow -->|"the same code again"| reuse["Reuse passing jobs"]
  slow -->|"one slow shard"| shards["Balance shards"]
  cache --> again["Measure again"]
  lanes --> again
  reuse --> again
  shards --> again
```

- Unaffected tests start services: [select complete lanes](https://github.com/gigaverse-app/pytest-selective/blob/main/docs/ci.md#select-whole-ci-lanes).
- Identical declared work already passed: [reuse completion evidence](evidence-reuse.md), including independently passing jobs from partly failed workflows.
- One shard dominates: [copy the complete shard example](../examples/pytest-shards/README.md). Choose runner capacity separately from process count.
- Selection keeps growing: [audit dependencies and protect fixture scope](https://github.com/gigaverse-app/pytest-selective/blob/main/docs/selection-health.md).
- Tests hang or leave CPUs idle: [enable focused diagnostics](runners-and-diagnostics.md#resource-and-pytest-diagnostics).

Keep full checkpoints and required completion/coverage checks. Compare source
revisions, test identities and outcomes alongside elapsed time and summed runner
usage. The [optimization guide](ci-optimization.md) explains the combined workflow.
