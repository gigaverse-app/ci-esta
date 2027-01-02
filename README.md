![CI-esta: Let proven work rest. Measure the rest.](https://raw.githubusercontent.com/gigaverse-app/ci-esta/main/docs/assets/banner.png?v=e68364fbb504)

# CI-esta

**Run only the GitHub Actions work your change needs, in Python, Rust and Bun projects.**

[![CI](https://img.shields.io/github/actions/workflow/status/gigaverse-app/ci-esta/ci.yml?branch=main&label=CI)](https://github.com/gigaverse-app/ci-esta/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/ci-esta)](https://pypi.org/project/ci-esta/)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](https://pypi.org/project/ci-esta/)
[![Action: v1](https://img.shields.io/badge/action-v1-blue)](https://ci-esta.readthedocs.io/en/latest/docs/actions/)
[![Documentation](https://img.shields.io/readthedocs/ci-esta?label=docs)](https://ci-esta.readthedocs.io/en/latest/)
[![License: Apache 2.0](https://img.shields.io/github/license/gigaverse-app/ci-esta)](https://github.com/gigaverse-app/ci-esta/blob/main/LICENSE)

- **Affected tests only.** CI-esta follows your change through imports and packages to the pytest, `cargo-nextest` or `bun test` tests it can reach.
- **Passing jobs rest.** A lane, which is a job or group of jobs, does not run again when the same inputs already passed.
- **Failures first, if you add the step.** The tests that failed on your last push can run before the rest. [Set it up](https://ci-esta.readthedocs.io/en/latest/docs/failed-first/)
- **One required check.** The gate fails if a job failed, went missing, or was skipped without a plan.
- **Honest numbers.** The pull request report shows time to green, runner time and the critical path. A value it cannot measure is never shown as zero.

It is free, open source, and runs in your existing workflows on your own choice of runners.

<!-- chart:unchanged-nights -->
<picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/gigaverse-app/ci-esta/main/docs/assets/charts/unchanged-nights-dark.svg?v=abbc4b217e73"><img alt="Nothing changed: green in 38–41 s, not 15–16 min. Time to the required check, two runs of the same commit in each pair. Nov 1 and Nov 2 (estimated cost 21.0¢ to 1.8¢): Full checkpoint 15m 10s, Unchanged night 38s; Nov 8 and Nov 9 (estimated cost 23.4¢ to 1.8¢): Full checkpoint 16m 20s, Unchanged night 40s; Nov 15 and Nov 16 (estimated cost 22.2¢ to 1.8¢): Full checkpoint 16m 09s, Unchanged night 41s." src="https://raw.githubusercontent.com/gigaverse-app/ci-esta/main/docs/assets/charts/unchanged-nights-light.svg?v=ec88458a88ed" width="720"></picture>
<!-- /chart -->

Three pairs of browser test runs, each on one commit: **24× faster at 1/12 the estimated runner cost** when nothing relevant had changed. [See the six runs](https://ci-esta.readthedocs.io/en/latest/adoption-case-studies/)

## Try it on one pull request

Paste this into your coding agent from the root of your repository:

```text
Set up CI-esta in this repository. Fetch https://ci-esta.readthedocs.io/en/latest/agent-setup.md and follow it.
```

Your agent opens a pull request with the workflow changes and measurements for you to review. To set it up yourself, see the [quickstart](https://ci-esta.readthedocs.io/en/latest/docs/quickstart/), or [start with your language](#start-with-your-language).

## How it works

```mermaid
flowchart TD
  accTitle: How CI-esta handles a push
  accDescr: plan-work finds the lanes a change can reach. Lanes it cannot reach are skipped. For the others, resolve-lane-evidence looks for a receipt from a passing run with the same inputs. A match means the lane rests. Otherwise the affected tests run. An optional step runs earlier failures first. validation-gate checks every outcome. ci-observability reads the run afterwards and is not part of the gate.
  push["Push or pull request"] --> plan["<b>plan-work</b><br/>Which lanes can this change reach?"]
  plan -->|"not reached"| skip["Lane is skipped"]
  plan -->|"reached"| evidence["<b>resolve-lane-evidence</b><br/>Did these inputs already pass?"]
  evidence -->|"matching receipt"| rest["Lane rests"]
  evidence -->|"no proof"| run["Affected tests run<br/>(optional step: earlier<br/>failures first)"]
  skip --> gate["<b>validation-gate</b><br/>Was every outcome allowed?"]
  rest --> gate
  run --> gate
  gate -.->|"after the verdict"| report["<b>ci-observability</b><br/>Time, runner use, critical path"]
```

Each step is separate. The Python example below sets up planning and the gate. [Job reuse](https://ci-esta.readthedocs.io/en/latest/docs/evidence-reuse/) and [failures first](https://ci-esta.readthedocs.io/en/latest/docs/failed-first/) are steps you add.

### A failed plan always fails the gate

GitHub counts a skipped job as a pass, so a failed planner could turn a pull request green by skipping everything. CI-esta prevents that in two ways: lanes run when there is no successful plan, and the gate requires the plan itself.

```mermaid
flowchart LR
  accTitle: What a failed plan does
  accDescr: If planning succeeds, only lanes the plan marks false are skipped, and the gate passes when every other job succeeded. If planning fails, every lane runs so you still see test results, and the gate fails because planning is a required job.
  plan{"Did planning<br/>succeed?"}
  plan -->|"yes"| some["Skip only lanes<br/>marked false"]
  plan -->|"no"| all["Run every lane"]
  some --> jobs{"Did every other<br/>job succeed?"}
  jobs -->|"yes"| pass["Gate passes"]
  jobs -->|"no"| fail["Gate fails"]
  all --> fail
```

[How receipts work, and what CI-esta cannot see](https://ci-esta.readthedocs.io/en/latest/how-it-works/)

## Start with your language

Actions on `@v1` receive compatible updates. The command-line tool is on PyPI:

```bash
uv tool install 'ci-esta[selection]'
ci-esta doctor --root .   # what to improve first
```

### Python

Skip jobs that a change cannot reach, and restore your uv environment in the jobs that run:

```yaml
name: CI
on:
  pull_request:
  push:
    branches: [main]
permissions:
  contents: read
  actions: read
jobs:
  plan:
    runs-on: ubuntu-latest
    outputs:
      lanes: ${{ steps.plan.outputs.lanes || '{}' }}
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0
      - id: plan
        uses: gigaverse-app/ci-esta/actions/plan-work@v1
  tests:
    needs: [plan]
    if: ${{ !cancelled() && (needs.plan.result != 'success' || toJSON(fromJSON(needs.plan.outputs.lanes || '{}').tests) != 'false') }}
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
      - uses: gigaverse-app/ci-esta/actions/setup-cached-uv@v1
        with:
          python-version: '3.12'
      - run: uv run --no-sync pytest
  validation-gate:
    name: Validation gate
    needs: [plan, tests]
    if: ${{ !cancelled() }}
    runs-on: ubuntu-latest
    steps:
      - uses: gigaverse-app/ci-esta/actions/validation-gate@v1
        with:
          needs: ${{ toJSON(needs) }}
          planner: plan
          lanes: ${{ needs.plan.outputs.lanes || '{}' }}
          lane-jobs: '{"tests":["tests"]}'
```

To select test files inside a job as well, add [pytest-selective](https://github.com/gigaverse-app/pytest-selective).

<!-- chart:python-selection -->
<picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/gigaverse-app/ci-esta/main/docs/assets/charts/python-selection-dark.svg?v=9560ed07e3d1"><img alt="Python: run the tests the change can reach. Runner-seconds for two runs of the same commit. One MongoDB test (pytest-obligation): Every test 1,602 s, Affected tests 93 s; Package README (pytest-obligation): Every test 1,691 s, Affected tests 57 s; README (pytest-selective): Every test 627 s, Affected tests 48 s; One library test (due): Every test 747 s, Affected tests 388 s." src="https://raw.githubusercontent.com/gigaverse-app/ci-esta/main/docs/assets/charts/python-selection-light.svg?v=1decb76e28d4" width="720"></picture>
<!-- /chart -->

### Rust

Write a complete workflow that plans, checks and tests only the affected crates with `cargo-selective` and `cargo-nextest`:

```bash
ci-esta init cargo --write   # creates .github/workflows/rust-ci.yml
```

<!-- chart:rust-ci -->
<picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/gigaverse-app/ci-esta/main/docs/assets/charts/rust-ci-dark.svg?v=47d0319650bb"><img alt="Rust: CI time follows the size of the change. Runner-seconds per run, same workflow in each fork. oxc, 69 crates (full run: no Rust cache): Every job and test 513 s, One source file 273 s, Documentation edit 54 s; git-cliff, 2 crates (full run: no Rust cache for tests): Every job and test 452 s, One source file 189 s, Documentation edit 54 s; just, 3 packages (full run: warm Rust cache): Every job and test 136 s, Documentation edit 52 s. Source-file runs restored a warm Rust cache, so caching explains part of their saving." src="https://raw.githubusercontent.com/gigaverse-app/ci-esta/main/docs/assets/charts/rust-ci-light.svg?v=4f032b4e9544" width="720"></picture>
<!-- /chart -->

[Rust guide, with the runs and cache state behind this chart](https://ci-esta.readthedocs.io/en/latest/docs/rust-test-selection/)

### Bun and TypeScript

Select `bun test` files from Bun's own import graph. Your repository supplies the list of test files:

```yaml
- uses: actions/checkout@v7
  with:
    fetch-depth: 0
- uses: oven-sh/setup-bun@v2
- run: bun install --frozen-lockfile
- run: bun run test:inventory > "$RUNNER_TEMP/bun-inventory.json"  # your own script
- uses: gigaverse-app/ci-esta/actions/run-bun-tests@v1
  with:
    inventory: ${{ runner.temp }}/bun-inventory.json
```

<!-- chart:bun-selection -->
<picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/gigaverse-app/ci-esta/main/docs/assets/charts/bun-selection-dark.svg?v=71eb516e9303"><img alt="Bun: 60% fewer test files, 6% less waiting. Percent of the run with all 829 files, mean of two runs each on one commit. Before, 829 files 100%, Files run, 328 40%, Runner time 81%, Estimated cost 86%, Time to green 94%." src="https://raw.githubusercontent.com/gigaverse-app/ci-esta/main/docs/assets/charts/bun-selection-light.svg?v=f4711ba50394" width="720"></picture>
<!-- /chart -->

Here, most of the remaining wait was a build that selection does not shorten. [Bun guide and inventory format](https://ci-esta.readthedocs.io/en/latest/docs/bun-test-selection/)

Using Jest, Vitest, Playwright, Go or something else? CI-esta can still [skip and reuse whole jobs](https://ci-esta.readthedocs.io/en/latest/docs/non-python/) and [resume an interrupted Playwright run](actions/test-recovery/README.md).

## Passing work can rest, even after the merge

CI-esta can reuse a lane that passed earlier in the same pull request. It can also reuse the pull request's result on `main`, if the merge leaves the lane's declared inputs unchanged. To allow that, set `reuse-after-merge: 'true'`, declare the lane's inputs, and add the step that marks which pull request a run belongs to.

<!-- chart:lane-reuse -->
<picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/gigaverse-app/ci-esta/main/docs/assets/charts/lane-reuse-dark.svg?v=5775c6e56859"><img alt="A check that already passed does not run again. Time to the validation gate. dry-lint, push to main (before and after adoption): Checks run again 3m 48s, Passing PR reused 49s; CI-esta PR #423, next push (same pull request): First run 3m 55s, Passing lanes reused 1m 19s; CI-esta PR #432, after the merge (pull request, then main): Pull request 4m 25s, Passing PR reused 58s." src="https://raw.githubusercontent.com/gigaverse-app/ci-esta/main/docs/assets/charts/lane-reuse-light.svg?v=b5235cd278c9" width="720"></picture>
<!-- /chart -->

[Set up job reuse](https://ci-esta.readthedocs.io/en/latest/docs/evidence-reuse/) · [Every condition for reuse after a merge](https://ci-esta.readthedocs.io/en/latest/docs/evidence-reuse/#reuse-after-a-merge)

<details>
<summary><b>All measured results, with what changed in each repository</b></summary>

### Measured results across production and open-source repos

| Repository | Before | After | Key lever |
| --- | ---: | ---: | --- |
| Full-stack monorepo (TS + Python + Docker, anonymized) | `5m 3s` PR (`4m 0s` app PR) | **`1m 15s`** app PR · **`2m 27s`** full-Docker PR (**-51%**) · **`36s`** post-merge `main` | Per-lane `lanes-config`, [`setup-native-postgres@v1`](actions/setup-native-postgres/README.md) (`-34%`/`-35%`), [`docker-stage-key@v1`](actions/docker-stage-key/README.md) (`260s → 28s` image build), `reuse-after-merge` |
| [`gigaverse-app/dry-lint`](https://github.com/gigaverse-app/dry-lint/pull/259) | `4m 20s` PR (`3m 48s` prior `main` push; `23%` repeat waste) | **`49s`** post-merge `main` (**`59s`** runner time vs. `554s`) | `resolve-lane-evidence@v1` with `reuse-after-merge: 'true'` |
| [`gigaverse-app/ci-esta`](https://github.com/gigaverse-app/ci-esta/pull/423) (dogfooding) | `3m 55s`–`4m 25s` full PR (`632s`–`739s` runner time) | **`1m 19s`** same-PR reuse (`102s` runner) · **`58s`** post-merge `main` (`52s` runner) | 4/4 heavy lanes reused; 14-day `doctor` waste at **2.6%** |
| Rust trio: `git-cliff`, `just`, 69-crate `oxc` ([case study](https://ci-esta.readthedocs.io/en/latest/docs/benchmarks/2027-01-02-rust-ci-acceleration/)) | Same-workflow full: `452s` (`git-cliff`), `136s` (`just`), `513s` (`oxc`) · Adjusted pre-adoption (Rust checks and tests cold): `698s`, `131s`, `345–420s` | Docs: **`54s`** (`git-cliff`, **-88.1%** full / **-92.3%** adj.), **`52s`** (`just`, **-61.8%** / **-60.3%**), **`54s`** (`oxc`, **-89.5%** / **-84.3–87.1%**) · Warm code: **`189s`** (`git-cliff`), **`273s`** (`oxc`, **-20.9–35.0%** adj.) | [`cargo-selective v0.2.0`](https://github.com/aviadr1/cargo-selective) + [`ci-esta`](docs/rust-test-selection.md) (`run-cargo-tests`, scoped `cargo check`, `.gv-dependencies.yaml`; code runs combine selection + warm cache). Measured on CI-esta's `main` branch; adopters get these actions on `@v1` since `v1.58.0` |

[![Watch the CI-esta Rust promo video (19s): "Passed checks sleep. Only what's needed runs. 88% faster on Rust."](https://raw.githubusercontent.com/gigaverse-app/ci-esta/main/docs/assets/rust-ci-promo-poster.jpg)](https://github.com/aviadr1/cargo-selective/releases/download/v0.2.0/ci-esta-rust-promo.mp4)

*Docs-only PRs on `oxc` and `git-cliff`: about 88% fewer runner-seconds against a full run (`-89.5%` on `oxc`, `-88.1%` on `git-cliff`; same-workflow gate time fell `83.7%` on `oxc`, `73.6%` on `git-cliff`, and `24.6%` on `just`).*

[Watch the 19-second Rust overview (MP4)](https://github.com/aviadr1/cargo-selective/releases/download/v0.2.0/ci-esta-rust-promo.mp4) · [Read the Rust CI acceleration case study](https://ci-esta.readthedocs.io/en/latest/docs/benchmarks/2027-01-02-rust-ci-acceleration/) · [Read all case studies and reproducible CLI commands](https://ci-esta.readthedocs.io/en/latest/docs/case-studies/)

</details>

## Questions people ask first

- [Can CI-esta skip a test that would fail?](https://ci-esta.readthedocs.io/en/latest/faq/#can-ci-esta-skip-a-test-that-would-fail)
- [What happens when planning fails?](https://ci-esta.readthedocs.io/en/latest/faq/#what-happens-when-planning-fails)
- [How does it compare with Bazel, Turborepo and Nx?](https://ci-esta.readthedocs.io/en/latest/faq/#how-does-ci-esta-compare-with-bazel-turborepo-and-nx)
- [How much time will it save?](https://ci-esta.readthedocs.io/en/latest/faq/#how-much-time-will-ci-esta-save)

## Go deeper

- [Select affected tests](https://ci-esta.readthedocs.io/en/latest/docs/test-selection-policy/)
- [Reuse passing checks](https://ci-esta.readthedocs.io/en/latest/docs/evidence-reuse/)
- [Plan independent lanes](https://ci-esta.readthedocs.io/en/latest/docs/selected-gates/)
- [Cache environments](https://ci-esta.readthedocs.io/en/latest/docs/environment-cache/)
- [Balance test shards](https://ci-esta.readthedocs.io/en/latest/docs/learned-test-timings/)
- [Read the PR report](https://ci-esta.readthedocs.io/en/latest/docs/github-actions-observability/)

[Runner setup and diagnostics](https://ci-esta.readthedocs.io/en/latest/docs/runners-and-diagnostics/) · [All actions](actions/README.md) · [Contribute](CONTRIBUTING.md) · [License](LICENSE)

[Detailed adoption reference](ADOPTION-REFERENCE.md) — action recipes, execution profiles, benchmarks and evidence checks.

<details>
<summary>Project quality checks</summary>

<!-- dry-lint-progress:start -->
<a href="https://github.com/gigaverse-app/dry-lint"><picture><source media="(prefers-color-scheme: dark)" srcset="https://dry-lint-counter.gigaverse-oss.workers.dev/v1/sign.svg?theme=dark&amp;key=cfe8d51e3678507c54e1b07ca48075c79bc0ce43b98f12b051d8d66f002901c9&amp;name=gigaverse-app%2Fci-esta&amp;cleaned=20&amp;remaining=0&amp;dismissed=0"><img alt="dry-lint in gigaverse-app/ci-esta: new duplicates kept out of its pull requests, 20 old duplicates cleaned up, 0 remaining" src="https://dry-lint-counter.gigaverse-oss.workers.dev/v1/sign.svg?key=cfe8d51e3678507c54e1b07ca48075c79bc0ce43b98f12b051d8d66f002901c9&amp;name=gigaverse-app%2Fci-esta&amp;cleaned=20&amp;remaining=0&amp;dismissed=0" width="100%"></picture></a>

**Reviewed duplication debt** · Counts from the committed baselines.

| Accepted pairs | Remaining | Retired | Dismissed |
| :-- | --: | --: | --: |
| Functions | 0 | 20 | 0 |
| Models | Not initialized | — | — |

[Accepted backlog](.dry-lint/baseline.json) · [Weekly audit](https://github.com/gigaverse-app/ci-esta/actions/workflows/dry-lint-audit.yml)

Retired means a side was removed, or (functions only) the judge now finds the pair separate. It is not a count of refactors. Dismissals stay separate; an uninitialized model baseline is unknown.
<!-- dry-lint-progress:end -->

<!-- pytest-quint-connect:start -->
<!-- pytest-quint-connect:contracts merged-pr-evidence -->
<!-- pytest-quint-connect:evidence 3aae06771ba6dfbf renderer 1.4.1 -->
<a href="https://github.com/gigaverse-app/pytest-quint-connect#impact"><picture><source media="(prefers-color-scheme: dark)" srcset="https://pytest-quint-connect-counter.gigaverse-oss.workers.dev/v1/sign.svg?key=cfe8d51e3678507c54e1b07ca48075c79bc0ce43b98f12b051d8d66f002901c9&amp;name=gigaverse-app%2Fci-esta&amp;theme=dark"><img alt="What pytest-quint-connect&#x27;s contracts caught in gigaverse-app/ci-esta&#x27;s pull requests" src="https://pytest-quint-connect-counter.gigaverse-oss.workers.dev/v1/sign.svg?key=cfe8d51e3678507c54e1b07ca48075c79bc0ce43b98f12b051d8d66f002901c9&amp;name=gigaverse-app%2Fci-esta" width="100%"></picture></a>

<a href="https://github.com/gigaverse-app/pytest-quint-connect" title="Mutants are planted fake bugs: deliberately broken copies of the code, used only during this test run. Each must make some history diverge, proving the tests are meaningful: they would notice that kind of bug"><img alt="Quint contracts: 1 contract passed · 106 histories · 3/3 mutants caught" src="https://img.shields.io/badge/Quint_contracts-1_contract_passed_%C2%B7_106_histories_%C2%B7_3%2F3_mutants_caught-brightgreen"></a>

<details>
<summary>✅ 1 contract · 110/110 cases · 3/3 mutants caught · 106 histories</summary>

| | <img width="2000" height="1" align="right" alt="">Contract | Cases passed | [Mutants caught](https://github.com/gigaverse-app/pytest-quint-connect/blob/v1.4.1/docs/why.md#proof-that-the-tests-can-fail "Mutants are planted fake bugs: deliberately broken copies of the code, used only during this test run. Each must make some history diverge, proving the tests are meaningful: they would notice that kind of bug") |
| :-: | :-- | --: | --: |
| ✅ | `merged-pr-evidence` `merged_pr/test_merged_pr_contract.py::test_merged_pr`<br><sub>106 histories (6 witnesses, 100 samples, seed 17) · every action covered · Quint 0.33.1</sub> | 110/110 | 3/3 |

</details>

<details>
<summary>🧪 3 mutants (planted fake bugs), all caught</summary>

| Contract | [Mutant](https://github.com/gigaverse-app/pytest-quint-connect/blob/v1.4.1/docs/why.md#proof-that-the-tests-can-fail "Mutants are planted fake bugs: deliberately broken copies of the code, used only during this test run. Each must make some history diverge, proving the tests are meaningful: they would notice that kind of bug") | <img width="2000" height="1" align="right" alt="">What it breaks | Caught by | At |
| :-- | :-- | :-- | :-- | :-- |
| `merged-pr-evidence` | `open-admission` | Admit an unmerged PR as though it merged after validation | `witness-contractOpenTest`<br><sub>samples: 1/100 diverge</sub> | state 5, after `stage()` |
| `merged-pr-evidence` | `older-green` | Select the oldest successful run instead of the last admitted run | `witness-contractLastTest`<br><sub>samples: 0/100 diverge</sub> | state 7, after `stage()` |
| `merged-pr-evidence` | `dropped-publication` | Lose the admitted observation during history publication | `witness-contractRecoveryTest`<br><sub>samples: 0/100 diverge</sub> | state 11, after `publish()` |

</details>

<details open>
<summary>What <code>merged-pr-evidence</code> says</summary>

**Actions**, and the code each one drives:

- `init`: New HTTP boundary and real collector/history
- `push`: GitHub changes PR head
- `start`: GitHub admits a producer run
- `passGate`: GitHub records successful gate completion
- `finish`: GitHub completes producer
- `upload`: GitHub exposes measured-only artifact
- `expire`: GitHub expires artifact
- `closePR`: GitHub closes without merging
- `merge`: GitHub records merge cutoff
- `stage`: MergedPRTimingCollector.stage
- `publish`: publish_promotion
- `crash`: Discard local staging; keep published history
- `inspect`: Read staged source and published observations without mutation
- `automatic`: Use automatic discovery with whole-workflow completion before merge

**Invariant** `safety`, checked while sampling histories.

**Witnesses**, scenarios replayed exactly as written: `contractRecoveryTest`, `contractOpenTest`, `contractLastTest`, `contractInvalidTest`, `contractAutomaticTest`, `contractAutomaticLateTest`.

**Bounds**: seed `17` · max_samples `500` · max_steps `35` · n_traces `100`.

**Witness `contractRecoveryTest`, step by step**: the observation the model starts from, then what it expects each action to change.

| State | Action | Model expects |
| --: | :-- | :-- |
| `0` | `init()` | `{ published: Set(), staged: 0 }` |
| `1` | `start()` | unchanged |
| `2` | `passGate(r=1)` | unchanged |
| `3` | `merge()` | unchanged |
| `4` | `stage()` | unchanged |
| `5` | `finish(r=1, value='success')` | unchanged |
| `6` | `upload(r=1, value='valid')` | unchanged |
| `7` | `stage()` | `staged: 0 → 1` |
| `8` | `crash()` | `staged: 1 → 0` |
| `9` | `stage()` | `staged: 0 → 1` |
| `10` | `expire(r=1)` | unchanged |
| `11` | `publish()` | `published: Set() → Set(1)` |
| `12` | `publish()` | unchanged |
| `13` | `inspect()` | unchanged |

</details>

<sub>Generated by [pytest-quint-connect](https://github.com/gigaverse-app/pytest-quint-connect) from contract receipts; [what a passing run proves](https://github.com/gigaverse-app/pytest-quint-connect/blob/v1.4.1/docs/limits.md).</sub>
<!-- pytest-quint-connect:end -->

</details>
