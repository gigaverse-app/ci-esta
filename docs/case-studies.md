---
title: "Case studies: measured CI reductions and production lessons"
description: "Verified before-and-after measurements across an anonymized full-stack monorepo, gigaverse-app/dry-lint, gigaverse-app/ci-esta, and gigaverse-app/pytest-selective."
---

# Case studies: measured CI reductions and production lessons

Each study below reports measured GitHub Actions timings from real repositories — separating wall-clock time to the required gate from summed runner-seconds and rounded billing minutes. Where a workflow change also uncovered a production CI trap, the trap was turned into an upstream static check or action so other repositories catch it locally in under a second.

For earlier browser-workflow and Django monorepo studies, see [When CI can be 10× faster and cost one-tenth as much](../documentation/adoption-case-studies.md) and [From the trenches: faster, cheaper CI](../documentation/case-study.md).

## Summary of measured outcomes

<!-- chart:lane-reuse -->
<picture><source media="(prefers-color-scheme: dark)" srcset="assets/charts/lane-reuse-dark.svg"><img alt="A check that already passed does not run again. Time to the validation gate. dry-lint, push to main (before and after adoption): Checks run again 3m 48s, Passing PR reused 49s; CI-esta PR #423, next push (same pull request): First run 3m 55s, Passing lanes reused 1m 19s; CI-esta PR #432, after the merge (pull request, then main): Pull request 4m 25s, Passing PR reused 58s." src="assets/charts/lane-reuse-light.svg" width="720"></picture>
<!-- /chart -->

<details markdown="1">
<summary>Every repository, with what changed and the limits of each number</summary>

| Repository | What changed | Before | After | Scope and limits |
| --- | --- | ---: | ---: | --- |
| Anonymized full-stack monorepo (TypeScript + Python + Docker) | Per-lane `lanes-config`, native Postgres, fixed Docker BuildKit cache + `docker-stage-key@v1`, `reuse-after-merge` | `5m 3s` full-Docker PR (`4m 0s` app PR) | **`1m 15s`** app PR · **`2m 27s`** full-Docker PR (**-51%**) · **`36s`** post-merge `main` | End-to-end PR / `main` wall clock; all 5 lanes reused in `0s` on post-merge `main` |
| [`gigaverse-app/dry-lint`](https://github.com/gigaverse-app/dry-lint/pull/259) | Added `resolve-lane-evidence@v1` (`reuse-after-merge: 'true'`), completion receipts, and job timeouts in `ci.yml` | `4m 20s` PR (`3m 48s` prior `main` push; `398s`–`554s` runner time) | **`49s`** to gate on post-merge `main` (**`59s`** runner time, `4` rounded min) | 5 reusable lanes rested; `dry-lint on itself` and workflow lint still ran on `main` |
| [`gigaverse-app/ci-esta`](https://github.com/gigaverse-app/ci-esta/pull/423) (dogfooding) | Same-PR and post-merge evidence reuse across 4 heavy lanes + `check-repo --strict` | `3m 55s`–`4m 25s` full PR (`632s`–`739s` runner time, `16`–`19` rounded min) | **`1m 19s`** same-PR reuse (`102s` runner time) · **`58s`–`1m 04s`** post-merge `main` (`52s`–`58s` runner time) | 4 of 4 heavy lanes rested; 14-day `doctor` waste down to **2.6%** (`465s` of `17,758s`) |
| [`gigaverse-app/pytest-selective`](https://github.com/gigaverse-app/pytest-selective/pull/204) | Whole-lane routing + explicit gate fallback + PR `concurrency` cancellation | `16m 30s` full PR (`22` rounded min, `12` jobs); `211s` docs-only full control | **`3m 20s`** selective `main` push (`5` rounded min, **-79.8%** runner time); **`26s`** docs-only PR (**-87.7%**) | Unaffected matrices skipped; 14-day `doctor` waste at **7.0%** (`1,628s` of `23,236s`) |
| **Rust trio** (`git-cliff`, `just`, 69-crate `oxc`) · [Full Rust case study](benchmarks/2027-01-02-rust-ci-acceleration.md) | `cargo-selective v0.2.0` + `ci-esta` (measured on `main`; on `@v1` since `v1.58.0`), scoped `cargo check`, `.gv-dependencies.yaml` reader controls, lane reuse | Same-workflow full: `452s` (`git-cliff`), `136s` (`just`), `513s` (`oxc`) · Adjusted pre-adoption (Rust checks and tests cold): `698s`, `131s`, `345–420s` | Docs: **`54s`** (`git-cliff`, **-88.1%** / **-92.3%** adj.), **`52s`** (`just`, **-61.8%** / **-60.3%**), **`54s`** (`oxc`, **-89.5%** / **-84.3–87.1%**) · Warm code: **`189s`** (`git-cliff`, **-58.2%** / **-72.9%**), **`273s`** (`oxc`, **-46.8%** / **-20.9–35.0%**) | Combined `cargo-selective` + `ci-esta`; full `oxc` & `git-cliff` test runs were Rust-cold while code PRs were warm; adjusted `git-cliff` `698s` includes `61s` `Check` & Tarpaulin coverage |

</details>

---

## 1. Anonymized Production Full-Stack Monorepo (TypeScript + Python + Docker)

A production full-stack monorepo running TypeScript application tests, Python services, PostgreSQL-backed API tests, Chromium end-to-end tests, and a multi-stage Docker staging build adopted CI-esta in stages and measured each change individually.

### Before and after by bottleneck

| Metric / lane | Before | After | Measured delta | What drove the change |
| --- | ---: | ---: | ---: | --- |
| App-only PR wall clock | `4m 0s` | **`1m 15s`** | **-68.8%** (`-2m 45s`) | Per-lane `lanes-config` receipts skip unaffected Docker preview builds |
| Full-Docker PR wall clock | `5m 3s` | **`2m 27s`** | **-51.5%** (`-2m 36s`) | Native Postgres + fixed BuildKit GHA cache + base-stage-gated `cache-to` |
| Post-merge `main` wall clock | `5m 3s` | **`36s`** | **-88.1%** (`-4m 27s`) | `reuse-after-merge: 'true'` reuses all 5 proven PR lanes in `0s` |
| API test job (PostgreSQL) | `73s` | **`48s`** | **-34%** (`-25s`) | Replaced Docker `services: postgres:15` with [`setup-native-postgres@v1`](../actions/setup-native-postgres/README.md) |
| Chromium E2E job (PostgreSQL) | `85s` | **`55s`** | **-35%** (`-30s`) | Replaced Docker `services: postgres:15` with [`setup-native-postgres@v1`](../actions/setup-native-postgres/README.md) |
| Staging Docker image build step | `260s` | **`28s`** | **-89%** (`-232s`) | Fixed silent `type=gha` no-op in `run:` + base-stage-gated `cache-to` via [`docker-stage-key@v1`](../actions/docker-stage-key/README.md) |
| Total Docker build job | `3m 29s` / `5m 15s` | **`1m 46s`** | **-49% to -66%** | 100% cached base layers without redundant `mode=max` exports on every commit |

### Four production lessons turned into upstream CI-esta guards

1. **Docker `services: postgres` pays a 25–30s container pull/init tax on every job.**
   Switching both the API and Chromium E2E jobs from GitHub's Docker `services: postgres:15` block to [`gigaverse-app/ci-esta/actions/setup-native-postgres@v1`](../actions/setup-native-postgres/README.md) cut `25s` off API tests (`73s → 48s`) and `30s` off Chromium E2E (`85s → 55s`) with identical test coverage. `ci-esta doctor` now flags container-init overhead and points directly to `setup-native-postgres@v1`.

2. **Calling `docker buildx --cache-from type=gha` in a `run:` step silently does nothing (`gha-cache-in-shell`).**
   Plain shell steps do not inherit GitHub's internal Actions cache runtime variables (`ACTIONS_CACHE_URL` / `ACTIONS_RESULTS_URL`), so `type=gha` inside `run:` silently misses on every build. Moving to `docker/build-push-action` (or exposing the runtime with `crazy-max/ghaction-github-runtime`) turned a `260s` staging image build into `28s`. Upstreamed as the blocking `gha-cache-in-shell` check in [PR #430](https://github.com/gigaverse-app/ci-esta/pull/430) ([workflow waste checks](workflow-waste.md)).

3. **The `reuse-after-merge` × `cache-to` Catch-22 (`reuse-after-merge-starves-cache`).**
   Exporting `cache-to: type=gha,mode=max` on every PR adds 1–2 minutes of upload overhead, so teams commonly restrict `cache-to` to `push` on `main`. Once `resolve-lane-evidence` enables `reuse-after-merge: 'true'`, post-merge `main` skips the Docker job because the PR already proved it — which means `main` stops writing to the cache and hit rates drop to 0%.
   The durable fix hashes only the slow base stages with [`docker-stage-key@v1`](../actions/docker-stage-key/README.md) and gates `cache-to` on a weekly-scoped warm-marker probe (`lookup-only: true`), exporting only when base layers actually change or the weekly epoch rolls over. Upstreamed as `reuse-after-merge-starves-cache` in `ci-esta check-repo --strict` ([PR #430](https://github.com/gigaverse-app/ci-esta/pull/430)).

4. **Missing `checks: read` on `resolve-lane-evidence` and validating lane boundaries before merge.**
   When a planner job sets explicit `permissions:` without `checks: read`, check-run listing-lag recovery receives HTTP 403. [PR #426](https://github.com/gigaverse-app/ci-esta/pull/426) classifies HTTP 403 explicitly as `permission_denied` in the PR report and makes missing `checks: read` a blocking `check-repo` failure. To verify per-lane `lanes-config` boundaries before turning on reuse, [`ci-esta replay`](quickstart.md) ([PR #423](https://github.com/gigaverse-app/ci-esta/pull/423)) replays proposed path configs against historical runs and exits non-zero under `--strict` if any real historical failure would have been hidden.

---

## 2. `gigaverse-app/dry-lint`: eliminating 23% post-merge repeat waste

`gigaverse-app/dry-lint` already used [`plan-work@v1`](../actions/plan-work/action.yml), [`setup-cached-uv@v1`](../actions/setup-cached-uv/action.yml), and `validation-gate@v1`, so docs-only and narrowly scoped PRs already skipped unrelated lanes. Yet every squash merge still re-ran the full test matrix, contract suite, viewer/counter checks, and 3-OS consumer-install matrix on `push` to `main` for the exact tree that had just passed on the PR.

### Measured 14-day baseline (`ci-esta doctor`)

- Recorded in [dry-lint#259](https://github.com/gigaverse-app/dry-lint/pull/259): **`2,343s`** (`39m` wall / **`77` billed min** across 5 merges = **`23%` of total CI**) spent repeating identical passing PR jobs on `push` to `main` in `.github/workflows/ci.yml`.
- Across all workflows over 14 days (`88` completed runs, `285` jobs, `3h 9m 3s` / `11,343s` total runner time), `ci-esta doctor --repository gigaverse-app/dry-lint --since 14d` identified up to **`44m 1s` (`2,641s`, `92` billed min, `23.3%`)** of avoidable `waste:same_code` repeats across `ci.yml` (`2,402s`), `dryer.yml` (`125s`), and `docs.yml` (`114s`).

### What [PR #259](https://github.com/gigaverse-app/dry-lint/pull/259) changed

- Wired [`resolve-lane-evidence@v1`](../actions/resolve-lane-evidence/action.yml) (`reuse-after-merge: 'true'`) in `select-tests` with read-only `checks: read` and completion receipt steps across 5 reusable lanes (`tests`, `counter`, `viewer`, `contracts`, `package`).
- Explicitly excluded `dogfood` (`dry-lint on itself`) from reusable lanes so every `push` to `main` still folds merged PRs into the duplication ledger, and added `timeout-minutes` to every job.

### Verified post-merge proof on PR #259 (`5ee2e3b`)

| Run | Event | Time to `Validation gate` | Executed jobs | Raw runner time | Rounded min |
| --- | --- | ---: | ---: | ---: | ---: |
| [PR #259 full validation (`53216797519`)](https://github.com/gigaverse-app/dry-lint/actions/runs/53216797519) | `pull_request` | `4m 20s` | `12` | `9m 14s` (`554s`) | `18` |
| [PR #258 post-merge push before #259 (`50931619884`)](https://github.com/gigaverse-app/dry-lint/actions/runs/50931619884) | `push` (`main`) | `3m 48s` | `8` | `6m 38s` (`398s`) | `13` |
| [PR #259 post-merge push after #259 (`53219306488`)](https://github.com/gigaverse-app/dry-lint/actions/runs/53219306488) | `push` (`main`) | **`49s`** (`50s` wall) | **`4`** | **`59s`** | **`4`** |

On the post-merge run `53219306488`, `Select tests` (`19s`) verified the PR #259 completion receipts and rested all 5 heavy lanes, while `Lint the action and workflows` (`17s`), `dry-lint on itself` (`17s`), and `Validation gate` (`6s`) still executed cleanly. `ci-esta check-repo --strict` passes with **0 blocking violations across 9 workflow files**.

---

## 3. `gigaverse-app/ci-esta`: dogfooding evidence reuse and `<1s` contract checks

`ci-esta` validates itself with 4 heavy lanes (`Test suite`, `Python compatibility`, `Runtime contracts`, and `Merged PR evidence contract`) alongside `Evidence plan`, `quality`, and `Validation gate`.

### Measured full vs. reused runs

| Run | Event and mode | Time to `Validation gate` | Executed jobs | Raw runner time | Rounded min |
| --- | --- | ---: | ---: | ---: | ---: |
| [PR #423 full run (`53218772227`)](https://github.com/gigaverse-app/ci-esta/actions/runs/53218772227) | `pull_request` (4/4 heavy lanes ran) | `3m 55s` (`4m 12s` wall) | `10` | `10m 32s` (`632s`) | `16` |
| [PR #423 reused push (`53219316608`)](https://github.com/gigaverse-app/ci-esta/actions/runs/53219316608) | `pull_request` (4/4 heavy lanes rested) | **`1m 19s`** (`35s` plan + `19s` quality + `6s` gate + queue) | **`6`** | **`1m 42s` (`102s`)** | **`6`** |
| [PR #423 post-merge (`53219545566`)](https://github.com/gigaverse-app/ci-esta/actions/runs/53219545566) | `push` (`main`, 4/4 lanes reused) | **`1m 04s`** | **`3`** | **`58s`** | **`3`** |
| [PR #432 full run (`53235004108`)](https://github.com/gigaverse-app/ci-esta/actions/runs/53235004108) | `pull_request` (4/4 heavy lanes ran) | `4m 25s` (`4m 42s` wall) | `10` | `12m 19s` (`739s`) | `19` |
| [PR #432 post-merge (`53235534011`)](https://github.com/gigaverse-app/ci-esta/actions/runs/53235534011) | `push` (`main`, 4/4 lanes reused) | **`58s`** (`23s` plan + `24s` quality + `5s` gate) | **`3`** | **`52s`** | **`3`** |

- On PR #423, same-PR evidence reuse cut raw runner time by **83.9%** (`632s → 102s`) while `Validation gate` still verified the receipt in **`6s`**.
- On PR #432, post-merge reuse cut raw runner time by **93.0%** (`739s → 52s`) and wall clock to the gate from `4m 25s` to **`58s`**.
- Across 14 days of live history (`199` completed runs, `446` jobs, `4h 55m 58s` / `17,758s` used), `ci-esta doctor --repository gigaverse-app/ci-esta --since 14d` reports total avoidable waste down to **`7m 45s` (`465s`, `2.6%`)** — an order of magnitude below `dry-lint`'s pre-#259 `23.3%`.
- `ci-esta check-repo --strict` checks all 14 workflow files locally in `<1s`, catching missing `concurrency` cancellation rules, `checks: read` gaps, `gha-cache-in-shell`, and `reuse-after-merge-starves-cache` before push.

---

## 4. `gigaverse-app/pytest-selective`: safe lane skips and gate contract checks

`pytest-selective` uses its own lane planner to skip its 6-cell OS/Python test matrix, `pytest-minimum`, and Quint contract job when a change affects only workflow/docs/packaging boundaries, while keeping `quality`, `distributions`, and `Validation gate` running.

- **Docs-only same-head pair** ([full `39849815319`](https://github.com/gigaverse-app/pytest-selective/actions/runs/39849815319) vs. [selected `39849575401`](https://github.com/gigaverse-app/pytest-selective/actions/runs/39849575401)): **`211s → 26s`** elapsed (**-87.7%**), **`627s → 48s`** runner-seconds (**-92.3%**), **`10 → 3`** executed jobs.
- **Static contract hardening in [PR #204](https://github.com/gigaverse-app/pytest-selective/pull/204):** `ci-esta check-repo --strict` caught a missing explicit `lanes` fallback (`needs.select-tests.outputs.lanes || '{}'`) on `Public action gate` in `.github/workflows/public-actions.yml` and missing PR `concurrency` rules in `public-actions.yml` and `pr-title.yml`. After fixing both, `check-repo --strict` passes with **0 blocking violations across 12 workflow files**.
- **Selective post-merge run on PR #204:** Full PR validation ([`53282818495`](https://github.com/gigaverse-app/pytest-selective/actions/runs/53282818495)) used `16m 30s` raw runner time across `12` jobs (`22` rounded min). The post-merge `push` on `main` ([`53283847085`](https://github.com/gigaverse-app/pytest-selective/actions/runs/53283847085)) skipped the unaffected test matrix, `pytest-minimum`, and Quint contract lanes, finishing in **`3m 20s` (`200s`)** raw runner time across `4` jobs (`5` rounded min, **-79.8%** runner time).
- **Live 14-day `ci-esta doctor` (`195` completed runs, `465` jobs, `6h 27m 16s` / `23,236s` total):** avoidable waste is **`27m 8s` (`1,628s`, `7.0%`)**, all from `waste:same_code` repeats on post-merge runs that can be retired next with `reuse-after-merge`.

---

## Reproduce these checks on your own repository

Every measurement and guard in these studies comes from read-only CLI commands you can run against your own repository before changing a single workflow line:

```bash
# 1. Rank 14-day measured runner waste, step bottlenecks, and static adoption gaps
export GH_TOKEN="$(gh auth token)"
ci-esta doctor --root . --repository OWNER/REPO --since 14d

# 2. Enforce static workflow, permission, gate, and cache-starvation contracts in <1s
ci-esta check-repo --root . --strict

# 3. Counterfactually simulate proposed per-lane input paths against saved run history
ci-esta runs --repository OWNER/REPO --since 30d --runners > runs.jsonl
ci-esta replay --root . --history runs.jsonl --workflow ci.yml \
  --lanes-config .github/ci-lanes.json --strict
```

See [Find wasted runner time](run-waste.md), [Reuse successful job evidence](evidence-reuse.md), [Evidence discovery internals](evidence-discovery.md), [Validate skipped test lanes](selected-gates.md), and [Report before-and-after impact](measured-impact.md) for the full contracts and limits behind each metric.
