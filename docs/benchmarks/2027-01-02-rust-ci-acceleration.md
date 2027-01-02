---
title: "Rust CI acceleration case study: git-cliff, just, and 69-crate oxc"
description: "Same-workflow Wave 2 comparisons and adjusted pre-adoption GitHub Actions measurements of CI-esta and cargo-selective v0.2.0 across git-cliff, just, and 69-crate oxc."
---

# Rust CI acceleration case study: `git-cliff`, `just`, and 69-crate `oxc`

This study reports live GitHub Actions measurements from adopting
[CI-esta](https://github.com/gigaverse-app/ci-esta) together with
[`cargo-selective`](https://github.com/aviadr1/cargo-selective) across three open-source Rust
repositories of increasing scale:

1. **`aviadr1/git-cliff`** (fork of `orhun/git-cliff`) — 2 crates, 7 test targets, 165 `cargo-nextest` tests, hybrid Rust + Node/website CI.
2. **`aviadr1/just`** (fork of `casey/just`) — 1 primary crate (3 workspace packages), 4 test targets, 2,627 `cargo-nextest` tests, including non-Rust `README.md` test readers.
3. **`aviadr1/oxc`** (fork of `oxc-project/oxc`) — 69 crates, 165 targets (`94` `test = true`), 6,391 `cargo-nextest` tests + 203 doctests, polyglot Rust + TypeScript (`npm/runtime`) monorepo.

Rollout phases referenced below:

- **Wave 1** — initial rollout using `cargo-selective v0.1.0`, manual per-crate lane roots in
  `.github/ci-lanes.json`, custom installer steps, and unscoped `Workspace Check` (`--workspace`).
- **Wave 2** — follow-up rollout using `cargo-selective v0.2.0`, runner-scoped lanes, built-in
  `cargo-selective` + `cargo-nextest` installation, scoped `cargo check`/Clippy/MSRV package
  closures, split feature caches, and `cache-workspace-crates: true`.

**Attribution & methodology standards:**

- **Toolkit refs measured:** The fork workflows pinned CI-esta's `main` branch during the trial, and
  every Wave 2 run below was created before `v1.58.0` (`9b3104f`) was published at `13:09:19Z` on
  2027-01-02. In most Wave 2 jobs, CI-esta actions resolved to `42891e0` (some to `552e2f7` or
  `9b3104f`). Only in `oxc` run `53301806992` did every CI-esta action resolve to `9b3104f`. Action
  names below have no version because the runs used `main`, not a release. `v1.58.0` is now
  published on `@v1` for adopters.
- **Same-workflow Wave 2 comparisons vs. adjusted pre-adoption totals:** We lead with each
  repository's **same-workflow Wave 2** runs (full default-branch push vs. selective PR; `master` in `just`, `main` in the others) and disclose cache
  state on every row: full `oxc` and full `git-cliff` test jobs were Rust-cache cold while the
  scoped code PRs restored warm caches, so those code-PR deltas combine selection with caching
  rather than isolating selection alone. Pre-adoption comparisons use **adjusted totals** that
  exclude dropped jobs (`Benchmarks`/`Profiler`/`Nix` in `git-cliff`; `macos-latest`/`windows-latest`
  in `just`) and note remaining job-content differences explicitly.
- **Combined-stack attribution:** End-to-end CI savings come from **`cargo-selective` + `ci-esta`
  together** (static Rust graph + `.gv-dependencies.yaml` reader declarations + lane planning +
  `run-cargo-tests` + receipt reuse). Standalone `cargo-selective plan` without
  `.gv-dependencies.yaml` conservatively selects **`83 / 94` `oxc` test targets** on a `README.md`
  edit because `oxc` contains `242` undeclared dynamic `fs` / `process` / `macro` readers
  (`scope: any`).
- **Honest timing & billing bounds:** Every claim cites its exact PR, GitHub Actions run ID, commit
  SHA, diff, cache state, and executed vs. skipped jobs/tests. Rounded runner minutes apply a
  per-job ceiling to GitHub timestamps; they are **estimates, not a billing record**.

---

## Executive summary

- **Same-workflow Wave 2 comparisons (identical workflow files, individual runs):**
  - Docs-only PRs used **`89.5%` fewer runner-seconds on `oxc`** (`513s → 54s`, `405s → 66s` gate
    wall, **-83.7%**), **`88.1%` fewer on `git-cliff`** (`452s → 54s`, `178s → 47s` gate wall,
    **-73.6%**), and **`61.8%` fewer on `just`** (`136s → 52s`, `65s → 49s` gate wall, **-24.6%**)
    — even though PR runs also pay `10–13s` for `CI report`, which `push` runs omit. Note that
    docs-only PRs started zero Rust jobs, while the `oxc` and `git-cliff` full denominators had cold
    Rust caches (only `just` was warm).
  - Warm scoped code PRs used **`58.2%` fewer runner-seconds on `git-cliff`** (`452s → 189s`,
    `178s → 119s` gate wall) and **`46.8%` fewer on `oxc`** (`513s → 273s`, `405s → 219s` gate
    wall); these combine selection with warm Rust caches against cold full runs.
- **Adjusted pre-adoption comparisons (no pre-adoption check, lint or test job restored a
  Rust cache; `just`'s `6s` `pages` job did):**
  - **`aviadr1/git-cliff`** (`698s` adjusted baseline, which still includes a `61s` `Check` job and
    `cargo tarpaulin` coverage dropped in the adopted workflow; `637s` without `Check`): Wave 2
    docs-only `54s` (**-92.3%** vs. `698s`; **-91.5%** vs. `637s`); Wave 2 warm scoped `logger.rs`
    `189s` (**-72.9%** vs. `698s`; **-70.3%** vs. `637s`).
  - **`aviadr1/oxc`** (`345–420s` across all three Rust-cold pre-adoption runs): Wave 2 docs-only
    `54s` (**84.3–87.1%** reduction; `66s` gate wall); Wave 1 cross-language `npm/runtime` `152s`
    (**55.9–63.8%** reduction, cold Rust cache, strictly `37 / 6,391` tests); Wave 2 warm scoped
    `oxc_minifier` `273s` (**20.9–35.0%** reduction; `219s` gate wall = **37.1–48.2%** vs.
    `348–423s` elapsed).
  - **`aviadr1/just`** (`131s` adjusted Linux baseline): Wave 2 docs-only `52s` (**-60.3%**; `49s`
    gate wall including `17s` runner queue).
- **Wave 2 config collapse & shipped `cargo-selective v0.2.0` cold graph speedup:**
  - `oxc` `.github/ci-lanes.json` collapsed from **322 lines / 138 per-crate roots → 39 lines / 3
    top-level roots** ([`aviadr1/oxc#7`](https://github.com/aviadr1/oxc/pull/7)), deleting the custom
    installer action and scoping `Workspace Check` (`cargo ck`) to **14 / 69 crates** on
    `oxc_minifier`.
  - Released `cargo-selective v0.2.0` Linux binaries cut cold `graph` medians from `11.0s → 3.7s`
    (`git-cliff`), `3.2s → 1.7s` (`just`), and `9.6s → 2.7s` (`oxc`), downloading **`0` `.crate`
    archives** (down from `454`, `153`, and `372` archives) with byte-for-byte parity against full
    `guppy` metadata.

---

## Watch the 19-second overview

<video controls playsinline preload="metadata" poster="https://raw.githubusercontent.com/gigaverse-app/ci-esta/main/docs/assets/rust-ci-promo-poster.jpg" style="width: 100%; max-width: 960px; border-radius: 10px;">
  <source src="https://github.com/aviadr1/cargo-selective/releases/download/v0.2.0/ci-esta-rust-promo.mp4" type="video/mp4">
</video>

<!-- GitHub removes the player above and the style below, so it shows this poster. The site shows only the player. -->
<p style="display: none"><a href="https://github.com/aviadr1/cargo-selective/releases/download/v0.2.0/ci-esta-rust-promo.mp4"><img src="https://raw.githubusercontent.com/gigaverse-app/ci-esta/main/docs/assets/rust-ci-promo-poster.jpg" alt="Watch the 19-second CI-esta Rust promo video: Passed checks sleep. Only what's needed runs. 88% faster on Rust." width="960"></a></p>

*19-second overview (1920×1080, 60 fps, H.264/AAC; music: "Disco Medusae" by Kevin MacLeod, CC BY 4.0):
"Every push. Every check. Every time. Again." → "CI-esta — Passed checks sleep. Only what's needed
runs. Split across workers." → "88% faster on Rust — Python too. Bun too." → "Let proven work rest."
[Direct MP4 download (19.9 MB)](https://github.com/aviadr1/cargo-selective/releases/download/v0.2.0/ci-esta-rust-promo.mp4).*

**Qualification for "88% faster on Rust":** this headline reflects **docs-only PR runner-seconds**
against a full Wave 2 run (`-89.5%` on `oxc`, `-88.1%` on `git-cliff`). Same-workflow wall time to
`Validation gate` fell **83.7%** on `oxc`, **73.6%** on `git-cliff`, and **24.6%** on `just`
(`-61.8%` runner-seconds on `just`, where fixed planning/gate overhead is a larger share of a
`136s` suite). Code-touching PRs save less because affected crates still compile and execute their
selected tests (see tables below).

---

## Live GitHub Actions measurements

All runs executed on public GitHub-hosted runners. `Gate wall` is workflow creation to
`Validation gate` completion (`created_at` to last job completion for pre-adoption baselines without
a gate). `Runner-s` is summed executed job duration (not elapsed time). Rounded runner minutes are
per-job ceiling estimates — **not billing invoices**.

### 1. Same-workflow Wave 2 comparisons (full default-branch push vs. selective PR)

Each row compares runs on the **exact same Wave 2 workflow file** (individual observations; PR runs
also include `10–13s` of `CI report` that `push` runs omit). Because the full `oxc` run and both
full `git-cliff` test jobs had cold Rust caches while the scoped code PRs restored warm caches, the
scoped code deltas **combine selection with warm caches** and do not isolate selection alone.

| Repo | Full default-branch checkpoint (Rust cache state) | Selective docs-only PR (Δ runner-s / gate wall) | Selective warm code PR (cache state; Δ runner-s / gate wall) |
| --- | --- | --- | --- |
| **`oxc`** (69 crates) | [`53301037843`](https://github.com/aviadr1/oxc/actions/runs/53301037843) · `513s` / `405s` gate (`4` jobs; **cold** Check & Test) | [PR #8](https://github.com/aviadr1/oxc/pull/8) [`53301049158`](https://github.com/aviadr1/oxc/actions/runs/53301049158) · **`54s`** (**-89.5%**) / `66s` gate (**-83.7%**, 0 Rust jobs) | [PR #9](https://github.com/aviadr1/oxc/pull/9) [`53301806992`](https://github.com/aviadr1/oxc/actions/runs/53301806992) · **`273s`** (**-46.8%**) / `219s` gate (**-45.9%**; **warm** 213 MB Check + 981 MB Test caches) |
| **`git-cliff`** (2 crates) | [`53300605606`](https://github.com/aviadr1/git-cliff/actions/runs/53300605606) · `452s` / `178s` gate (`9` jobs; **cold** both test jobs) | [PR #6](https://github.com/aviadr1/git-cliff/pull/6) [`53300633855`](https://github.com/aviadr1/git-cliff/actions/runs/53300633855) · **`54s`** (**-88.1%**) / `47s` gate (**-73.6%**, 0 Rust jobs) | [PR #7](https://github.com/aviadr1/git-cliff/pull/7) [`53301038543`](https://github.com/aviadr1/git-cliff/actions/runs/53301038543) · **`189s`** (**-58.2%**) / `119s` gate (**-33.1%**; **warm** all Rust caches) |
| **`just`** (3 packages) | [`53299962577`](https://github.com/aviadr1/just/actions/runs/53299962577) · `136s` / `65s` gate (`7` jobs; **warm**) | [PR #7](https://github.com/aviadr1/just/pull/7) [`53300135906`](https://github.com/aviadr1/just/actions/runs/53300135906) · **`52s`** (**-61.8%**) / `49s` gate (**-24.6%**, 0 Rust jobs) | *(see Wave 1 reader, reuse & canary runs below)* |

### 2. Adjusted pre-adoption totals vs. Wave 2 live runs

These are **adjusted pre-adoption totals, not matched workloads** — every pre-adoption run executed
without a Rust cache for its check, lint, or test jobs, and `git-cliff`'s pre-adoption workflow
performed extra check/coverage work noted below.

| Repo | Wave 2 scenario | PR & run | Diff / workload | Cache state | Adjusted baseline → After runner-s (Δ) | Gate / elapsed wall | Jobs exec / skip |
| --- | --- | --- | --- | --- | ---: | ---: | ---: |
| **`git-cliff`** | Docs-only | [PR #6](https://github.com/aviadr1/git-cliff/pull/6) · [`53300633855`](https://github.com/aviadr1/git-cliff/actions/runs/53300633855) | `website/docs/index.md` (`0` Cargo; file-scoped `Links` `8s`) | N/A (Rust skipped) | `698s` → **`54s`** (**-92.3%**; **-91.5%** vs. `637s`) | **`47s`** gate (`59s` total) | `5 / 5` |
| **`git-cliff`** | Scoped Rust | [PR #7](https://github.com/aviadr1/git-cliff/pull/7) · [`53301038543`](https://github.com/aviadr1/git-cliff/actions/runs/53301038543) | `git-cliff/src/logger.rs` (`31/165` tests; parallel split caches; scoped `-p git-cliff` Clippy/MSRV) | **Warm** split caches (vs. cold baseline) | `698s` → **`189s`** (**-72.9%**; **-70.3%** vs. `637s`) | **`119s`** gate (`134s` total) | `8 / 2` |
| **`oxc`** | Docs-only | [PR #8](https://github.com/aviadr1/oxc/pull/8) · [`53301049158`](https://github.com/aviadr1/oxc/actions/runs/53301049158) | `README.md` (`0 / 94` targets; Check & Test skipped) | N/A (Rust skipped) | `345–420s` → **`54s`** (**-84.3% to -87.1%**) | **`66s`** gate (`79s` total) | `3 / 2` |
| **`oxc`** | Scoped crate | [PR #9](https://github.com/aviadr1/oxc/pull/9) · [`53301806992`](https://github.com/aviadr1/oxc/actions/runs/53301806992) | `crates/oxc_minifier/src/lib.rs` (`Workspace Check` `64s` for `14/69` crates; `Test Linux` `152s` for `9/94` targets / `1,210` tests) | **Warm** `ws-v2` cache (vs. cold baseline) | `345–420s` → **`273s`** (**-20.9% to -35.0%**) | **`219s`** gate (**-37.1% to -48.2%** vs. `348–423s`) | `5 / 0` |
| **`just`** | Docs-only | [PR #7](https://github.com/aviadr1/just/pull/7) · [`53300135906`](https://github.com/aviadr1/just/actions/runs/53300135906) | `GRAMMAR.md` (`4 / 4` lanes skipped; `17s` plan queue) | N/A (Rust skipped) | `131s` → **`52s`** (**-60.3%**) | **`49s`** gate (`63s` total) | `4 / 4` |

**Exact derivation of the adjusted pre-adoption totals (from raw GitHub API timestamps):**

- **`git-cliff` `698s` adjusted (`637s` without `Check`)** ([PR #1](https://github.com/aviadr1/git-cliff/pull/1), run [`53223874639`](https://github.com/aviadr1/git-cliff/actions/runs/53223874639)): sums `Test suite` (`273s`) + `Doctests` (`97s`) + `Lints` (`94s`) + `Formatting` (`16s`) + `Check Rust version` (`83s`) + `Check NodeJS tarball` (`20s`) + `Links` (`48s`) + `Typos` (`6s`) + `Check` (`61s`) = **`698s`**, excluding dropped `Benchmarks` (`496s`), `Run profiler` (`310s`), and `Build Nix flake` (`250s`). **Important workflow differences:** (1) `Check` (`61s`) has no job in the adopted workflow (`637s` without it); (2) `Test suite` (`273s`) ran `cargo tarpaulin` coverage and a Codecov upload (and pedantic Clippy was dropped in the adopted workflow) — its tests passed, and the job failed on the Codecov upload (`Token required - not valid tokenless upload`); (3) all of `git-cliff`'s pre-adoption Rust jobs with a cache step were cold, whereas `189s` (`53301038543`) restored warm caches.
- **`oxc` `345–420s` cold Rust range** (`348–423s` elapsed): all three passing pre-adoption runs of the clean single-job `ubuntu-24.04` workflow logged `No cache found` at `rust-cache`: [`53228625380`](https://github.com/aviadr1/oxc/actions/runs/53228625380) (`345s` / `348s` wall, [PR #1](https://github.com/aviadr1/oxc/pull/1)), [`53229315307`](https://github.com/aviadr1/oxc/actions/runs/53229315307) (`348s`, `main` push), and [`53229462874`](https://github.com/aviadr1/oxc/actions/runs/53229462874) (`420s` / `423s` wall, [PR #2](https://github.com/aviadr1/oxc/pull/2) — only the `pnpm` store restored; Rust cache missed).
- **`just` `131s` adjusted Linux subtotal** ([PR #1](https://github.com/aviadr1/just/pull/1), run [`53223679576`](https://github.com/aviadr1/just/actions/runs/53223679576)): sums the 4 Linux jobs — `test (ubuntu-latest)` (`42s`) + `msrv` (`46s`) + `lint` (`37s`) + `pages` (`6s`) = **`131s`**, excluding dropped `test (macos-latest)` (`70s`, plus `356s` queue wait) and `test (windows-latest)` (`148s`).

### 3. Wave 1 controls (cross-language readers, lane reuse, failed-first canary, and cold-cache audit)

| Repo | Wave 1 scenario | PR & run | Diff / workload | Cache state | Runner-s (vs. adjusted baseline) | Gate wall | Jobs exec / skip |
| --- | --- | --- | --- | --- | ---: | ---: | ---: |
| `git-cliff` | Docs-only (pre-scoped `lychee`) | [PR #3](https://github.com/aviadr1/git-cliff/pull/3) · [`53236574724`](https://github.com/aviadr1/git-cliff/actions/runs/53236574724) | `website/docs/index.md` (`Links` `94s`, 0 Cargo/Yarn) | N/A | `152s` (-78.2% vs. `698s`) | `138s` | `5 / 4` |
| `git-cliff` | Scoped Rust (cold test cache) | [PR #4](https://github.com/aviadr1/git-cliff/pull/4) · [`53236580221`](https://github.com/aviadr1/git-cliff/actions/runs/53236580221) | `git-cliff/src/logger.rs` (`5/7` targets) | **Cold** test miss; warm lint/MSRV | `266s` (-61.9% vs. `698s`) | `203s` | `7 / 2` |
| `git-cliff` | Repeat push (live lane reuse) | [PR #4](https://github.com/aviadr1/git-cliff/pull/4) · [`53237369798`](https://github.com/aviadr1/git-cliff/actions/runs/53237369798) | Repeat push (`Lints & Formatting` + `MSRV 1.88.0` reused) | **Warm** 668 MB cache (`18s` restore) | `215s` (-69.2% vs. `698s`) | `144s` | `6 / 3` |
| `just` | Docs-only | [PR #3](https://github.com/aviadr1/just/pull/3) · [`53236039720`](https://github.com/aviadr1/just/actions/runs/53236039720) | `GRAMMAR.md` (0 Cargo; 4 lanes skipped) | N/A | `51s` (-61.1% vs. `131s`) | `32s` | `4 / 4` |
| `just` | Positive non-Rust reader control | [PR #4](https://github.com/aviadr1/just/pull/4) · [`53236043645`](https://github.com/aviadr1/just/actions/runs/53236043645) | `README.md` (`Test Linux` + `Pages` ran; `Lint`/`MSRV` skipped; `Forbidden words` `58s`, incl. `54s` `ripgrep` install) | **Warm** 99 MB cache | `164s` (+25.2% vs. `131s`) | `102s` | `6 / 2` |
| `just` | Repeat push (`Pages` reuse) | [PR #4](https://github.com/aviadr1/just/pull/4) · [`53236475852`](https://github.com/aviadr1/just/actions/runs/53236475852) | Repeat push (`Pages` receipt reused; `Lint`/`MSRV` skipped) | **Warm** cache | `119s` (-9.2% vs. `131s`) | `103s` | `5 / 3` |
| `just` | Live failed-first canary | [PR #5](https://github.com/aviadr1/just/pull/5) · [`53236873149`](https://github.com/aviadr1/just/actions/runs/53236873149) | `ci-esta-previous-failures` ran `tests/lib.rs` first (`Forbidden words` `103s`, incl. `94s` `ripgrep` install) | **Warm** cache | `231s` | `131s` | `7 / 1` |
| `oxc` | Docs-only | [PR #4](https://github.com/aviadr1/oxc/pull/4) · [`53240200884`](https://github.com/aviadr1/oxc/actions/runs/53240200884) | 1-line `README.md` (0 Cargo; Check & Test skipped) | N/A | `63s` (-81.7% to -85.0% vs. `345–420s`) | `57s` | `3 / 2` |
| `oxc` | **Cross-language reader control** | [PR #6](https://github.com/aviadr1/oxc/pull/6) · [`53240208570`](https://github.com/aviadr1/oxc/actions/runs/53240208570) | `npm/runtime/package.json` (**`37 / 6,391`** tests in `0.115s`–`0.38s`; Check skipped) | **Cold** test miss (`~30s` compile) | **`152s`** (**-55.9% to -63.8%** vs. `345–420s`) | `165s` | `4 / 1` |
| `oxc` | Scoped leaf crate (**cold miss**) | [PR #5](https://github.com/aviadr1/oxc/pull/5) · [`53240204166`](https://github.com/aviadr1/oxc/actions/runs/53240204166) | `crates/oxc_minifier/src/lib.rs` (**`1,210 / 6,391`** tests in `5.48s` + `1/203` doctest) | **Cold** test miss (`~124s` compile); warm Check (`48.7s`) | `371s` (+7.5% to -11.7% vs. `345–420s`) | `296s` | `5 / 0` |

---

## Repository deep dives, catches, and honest caveats

### 1. `aviadr1/git-cliff` — hybrid Rust + Node/website CI

`git-cliff` has 2 Cargo crates (`git-cliff` and `git-cliff-core`), 7 test targets, and 165 `cargo-nextest`
tests alongside a Docusaurus website, a NodeJS tarball check, and an MSRV `1.88.0` job.

- **Upstream bug caught live ([`ci-esta#433`](https://github.com/gigaverse-app/ci-esta/pull/433)):**
  Editing `website/docs/index.md` initially still triggered `Check NodeJS tarball` because
  `WorkflowGraph.package_lanes()` misclassified any packaging job as a Python `uv build --wheel`
  lane when a repo contained a nested `pypi/pyproject.toml`. Fixing that upstream dropped docs-only
  runs to **0 Cargo runs and 0 Yarn tarball runs**.
- **Toolchain trap caught live:** `rust-toolchain.toml` (`channel = "stable"`) silently overrode
  `dtolnay/rust-toolchain@1.88.0` in the MSRV job back to `stable`. Setting `RUSTUP_TOOLCHAIN: 1.88.0`,
  asserting `rustc --version`, and invoking `cargo +1.88.0` restored true MSRV enforcement.
- **Wave 1 → Wave 2 bottlenecks eliminated (`PR #5`, `PR #6`, `PR #7`):**
  - In Wave 1, `Links` (`lychee`) scanned every website file on every docs PR (`94s` on `PR #3`,
    `80s` on `PR #4`), and sharing one `target/` cache across `--all-features` and
    `--no-default-features` bloated the archive to `668 MB` (`18.0s` restore). On repeat push
    `53237369798`, CI-esta reused `Lints & Formatting` and `Check Rust version` (`215s` across `6`
    executed jobs, `144s` gate wall).
  - Wave 2 ([`aviadr1/git-cliff#5`](https://github.com/aviadr1/git-cliff/pull/5)) scoped `lychee` to
    changed Markdown files (`94s → 8s`), split `--all-features` and `--no-default-features` into
    parallel jobs with separate `shared-key` caches (`44s` + `42s` in parallel on `PR #7`), and
    scoped Clippy/MSRV to `-p git-cliff`.
  - Result: docs-only dropped to **`54s` runner-seconds / `47s` gate wall** (**-88.1%** vs. `452s`
    Wave 2 full `main`; **-92.3%** vs. `698s` adjusted baseline), and warm scoped Rust dropped to
    **`189s` runner-seconds / `119s` gate wall** (**-58.2%** vs. cold `452s` Wave 2 full `main`;
    **-72.9%** vs. cold `698s` adjusted baseline).

### 2. `aviadr1/just` — non-Rust reader controls and failed-first canary

`just` is a single primary crate (3 workspace packages, 4 test targets, 2,627 `cargo-nextest` tests)
whose integration tests read repository documentation (`README.md`) at runtime.

- **Docs-only skip (`PR #3` & Wave 2 `PR #7`):** Editing `GRAMMAR.md` skipped all 4 Rust/Pages lanes
  (`Test Linux`, `MSRV`, `Lint`, `Pages`), finishing in `51s` runner-s / `32s` gate wall in Wave 1
  and **`52s` runner-s / `49s` gate wall** (including `17s` runner queue) in Wave 2 (**-61.8%** vs.
  `136s` Wave 2 full `master`, with warm Rust caches; **-60.3%** vs. `131s` adjusted Linux baseline).
- **Positive non-Rust reader control (`PR #4`, `53236043645`):** Because `.gv-dependencies.yaml`
  declares `just`'s integration test reader of `//README.md` (enforced by
  `ci-esta cargo-declarations --strict`), editing `README.md` *still ran* `Test Linux` (`49s`: `4s`
  warm 99 MB cache restore + `6.06s` for 2,627 tests) and `Pages` (`18s`), while safely skipping
  `Lint` and `MSRV`. On a repeat push (`53236475852`), `Pages` reused its receipt (`119s` runner-s).
- **Live failed-first canary (`PR #5`, `53236873149`):** Verified `resolve-previous-failures` +
  `run-cargo-tests` running previously failed `tests/lib.rs` first under a merged
  `ci-esta-previous-failures` nextest profile.
- **Honest profiling surprise:** On Wave 1 `PR #4` and `PR #5`, installing `ripgrep` via
  `sudo apt-get update && sudo apt-get install -y ripgrep` took **`54s`** and **`94s`** inside
  `58s` and `103s` `Forbidden words` jobs — longer than compiling and running all 2,627 Rust tests
  (`49s`)! On Wave 2 `PR #7`, `Forbidden words` dropped to `12s`.

### 3. `aviadr1/oxc` — 69-crate polyglot monorepo, cross-language proof, and warm vs. cold caches

`oxc` is a 69-crate Rust compiler toolchain (`165` targets, `94` testable, `6,391` `cargo-nextest`
tests, `203` doctests) with TypeScript/Node runtime packages (`npm/runtime/**`) and Vitest suites
co-located under `apps/`.

- **Standalone caveat (why `cargo-selective` + `ci-esta` work as a pair):** Running
  `cargo-selective plan` standalone on `oxc` *without* `.gv-dependencies.yaml` conservatively
  selects **`83 / 94` test targets on a `README.md` edit**, because `cargo-selective v0.2.0` finds
  **`242` dynamic runtime readers** (`fs_read`, `process`, `macro`, all `scope: any`) and refuses to
  guess from file extensions. Auditing those readers with `ci-esta cargo-declarations --strict` and
  declaring real cross-language inputs in `.gv-dependencies.yaml` unlocks `0 / 94` selection on
  `README.md` while keeping non-Rust inputs fail-closed.
- **Cross-language reader proof (`PR #6`, `53240208570`):** `crates/.gv-dependencies.yaml` declares
  `//npm/runtime/package.json` and `//npm/runtime/src/helpers/**` on `oxc_transformer`'s runtime
  helper tests. Editing `npm/runtime/package.json` skipped `Workspace Check` and executed **strictly
  `37 / 6,391` tests (`0.58%`)** in `0.115s`–`0.38s` nextest time, cutting runner-seconds by
  **55.9–63.8%** (`345–420s → 152s`) even on a cold test cache miss (`~30s` compile).
- **Parallel fixture race caught live:** Parallel `cargo-nextest` processes running `oxlint`'s
  `test_fix` raced on tracked fixture files and tripped `git diff --exit-code`. Adding
  `[test-groups]` `oxlint-inplace-fix` (`max-threads = 1`) in `.config/nextest.toml` serialized only
  those mutating tests without slowing the rest of the 6,391-test suite.
- **Wave 1 cold miss (`PR #5`, `371s`) → Wave 2 warm scoped (`PR #9`, `273s`) on `crates/oxc_minifier/src/lib.rs`:**
  - In Wave 1 `PR #5` (`53240204166`), `run-cargo-tests` ran `1,210 / 6,391` tests in `5.48s` +
    `1 / 203` doctest in `0.31s`, yet total runner-seconds were `371s` (`+7.5%` slower to `-11.7%`
    faster vs. the `345–420s` cold baseline; `296s` gate wall) for three reasons measured directly
    in raw step logs:
    1. **Cold `Swatinem/rust-cache@v2` miss (`~124s` compile):** `main` (`53239987295`) finished
       uploading its `253 MB` test cache at `03:15:44Z`, 3m 24s *after* `PR #5` checked at
       `03:12:20Z` (`No cache found`).
    2. **Doctest feature-unification recompile (`23.05s` for 1 `0.31s` doctest):** `nextest` compiled
       7 affected packages while `cargo test --doc` ran `-p oxc_minifier` (1 package), shifting
       Cargo's unified feature set and recompiling 46 shared crates.
    3. **Unscoped Wave 1 `Workspace Check` (`71s` / `48.7s` `cargo ck`):** Even on a 100% cache hit
       (`177 MB`), `Swatinem/rust-cache@v2`'s default `cache-workspace-crates: false` stripped all
       69 workspace `.rmeta`/`.rlib` artifacts and Wave 1 checked all `69 / 69` crates.
  - In Wave 2 `PR #9` (`53301806992`), with warm `ws-v2` workspace-crate caching (`213 MB` Check +
    `981 MB` Test hits) + scoped `Workspace Check` (**`14 / 69` crates** in `64s`, vs. `116s` cold
    on full Wave 2 `main`) + scoped `Test Linux` (**`9 / 94` targets** in `152s`, vs. `357s` cold on
    full Wave 2 `main`), total runner-seconds fell to **`273s`** (**-20.9% to -35.0%** vs. cold
    `345–420s` baseline; **-46.8%** vs. cold `513s` Wave 2 full `main`) and gate wall time fell to
    **`219s`** (**-37.1% to -48.2%** vs. `348–423s` baseline; **-45.9%** vs. `405s` Wave 2 full).

---

## Wave 2: eliminating boilerplate, cold downloads, and unscoped checks

Profiling Wave 1's raw logs drove upstream releases in `ci-esta` `v1.58.0` ([`ci-esta#441`](https://github.com/gigaverse-app/ci-esta/pull/441), live on `@v1`) and `cargo-selective v0.2.0`:

### 1. `oxc` configuration collapse: 322 lines → 39 lines

Wave 1 required enumerating `<member>/src` and `<member>/tests` for all 69 Cargo crates (`138` roots
× 2) in `.github/ci-lanes.json` so `apps/**/*.test.ts` Vitest files would not trigger Bun fallback.
Wave 2 added runner-scoped lanes ([`ci-esta#438`](https://github.com/gigaverse-app/ci-esta/pull/438)),
scoped Cargo check/clippy/doc/MSRV package planning ([`ci-esta#436`](https://github.com/gigaverse-app/ci-esta/pull/436)),
and built-in pinned `cargo-selective` + `cargo-nextest` auto-install + `ci-esta init cargo`
([`ci-esta#437`](https://github.com/gigaverse-app/ci-esta/pull/437)).

In [`aviadr1/oxc#7`](https://github.com/aviadr1/oxc/pull/7) (merged, `+54 / -347` lines net):

| Area | Wave 1 (`aviadr1/oxc#3`) | Wave 2 (`aviadr1/oxc#7`) |
| --- | --- | --- |
| `.github/ci-lanes.json` | **322 lines**, 138 per-crate `src`/`tests` roots | **39 lines**, 3 roots (`["crates", "apps", "tasks"]`, `"runners": ["cargo"]`) + `"check"` (`"runners": ["cargo-check"]`) |
| Tool installation | Custom `.github/actions/install-cargo-selective` (23 lines) + manual `taiki-e/install-action@v2` | Deleted custom action & manual step; `install-cargo-selective: 'true'` on `plan-work` and `run-cargo-tests` |
| `Workspace Check` (`cargo ck`) | Always `--workspace` (**69 / 69** crates) | Scoped via `needs.plan.outputs.cargo-packages`: **14 / 69** crates on `oxc_minifier`, **1 / 69** on `napi/parser` |
| Rust build cache | `Swatinem/rust-cache@v2` default (`cache-workspace-crates: false`) | `cache-workspace-crates: true`, bumped `shared-key`, `save-if: ${{ github.ref == 'refs/heads/main' }}` |
| Checkout depth | `fetch-depth: 0` (`14–21s` per job on `oxc`) | `fetch-depth: 2` with conditional `--deepen=50` / `--unshallow` fallback |
| `.gv-dependencies.yaml` | Manual `comment_gaps.snap` & `napi_build::setup()` entries | Removed entries natively resolved by `cargo-selective v0.2.0` (`cargo-declarations --strict` exit `0`) |

### 2. Shipped `cargo-selective v0.2.0`: zero-crate-download cold graph & parallel AST scan

In `v0.1.0`, `cargo-selective graph` ran full `cargo metadata`, downloading `153–454` third-party
`.crate` archives (roughly `19–74 MB` compressed, expanding to `157–749 MiB` of unpacked on-disk
`CARGO_HOME` including extracted sources and registry index) on every cold planner runner just to
discover in-repo workspace edges.

[`cargo-selective v0.2.0`](https://github.com/aviadr1/cargo-selective/pull/2) replaced that with
`cargo metadata --format-version 1 --no-deps --offline` + `Cargo.lock` transitive traversal
(recovering in-repo `[patch.crates-io]` edges through external registry crates such as `oxc_allocator`
in `oxc`) + concurrent `cargo update --workspace --locked` lockfile-freshness verification + bounded
`std::thread::scope` parallel AST scanning. Any unsatisfied precondition falls back fail-closed to
full `guppy` metadata.

Released Linux binary medians and ranges (empty `CARGO_HOME` vs. warm `CARGO_HOME`, 6-core WSL2
host, 2027-01-02; `n = 3` for `v0.1.0`, `n = 5` for each `v0.2.0` column; matching
[`cargo-selective` docs](https://aviadr1.github.io/cargo-selective/how-it-works/#planning-without-downloading-crates)):

| Repository | Crates | `v0.1.0` cold (empty `CARGO_HOME`) | `v0.2.0` cold (empty `CARGO_HOME`, `--locked` check) | `v0.2.0` warm | `.crate` archives downloaded | Compressed archives / unpacked `CARGO_HOME` |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| **`git-cliff`** | 2 | `11.0s` (`9.0–25.1`) | **`3.7s`** (`2.4–6.8`, ~3.0×) | **`0.30s`** (review check: `0.32–0.33s`, ~30×–37× vs. cold `v0.1.0`) | `454 → 0` | `~74 MB` / `749 MiB` |
| **`just`** | 3 | `3.2s` (`2.7–3.3`) | **`1.7s`** (`1.4–2.0`, ~1.9×) | **`0.18s`** (~18× vs. cold `v0.1.0`) | `153 → 0` | `~19 MB` / `157 MiB` |
| **`oxc`** | 69 | `9.6s` (`9.4–10.1`) | **`2.7s`** (`2.4–4.4`, ~3.6×) | **`2.58s`** (~3.7× vs. cold `v0.1.0`) | `372 → 0` | `~55 MB` / `514 MiB` |

*Parity verification:* Across all three repositories, the released `v0.2.0` binary downloaded `0`
`.crate` archives and matched full `guppy` metadata byte for byte (for example, on `oxc` commit
`38da8952`, both paths produced `sha256=77d8e718…`, including `[patch.crates-io]` transitive edges).
Most remaining cold time in `v0.2.0` is fetching the sparse registry index for
`cargo update --workspace --locked`.

### 3. Why we kept the shared planner in Python instead of rewriting CI-esta in Rust

A profiling spike tested whether rewriting CI-esta's planner in Rust was justified:

- The largest planning bottleneck on Rust repos was `cargo-selective`'s cold crate download (already
  in Rust, fixed above in `v0.2.0`), not Python.
- `validation-gate` and `resolve-lane-evidence` are already JavaScript (`actions/github-script`) and
  start no Python at all (`0s` saved by Rust).
- Python's real hotspots were algorithmic: an `O(files × manifests)` scan, spawning one `git show`
  subprocess per workflow file, rebuilding `WorkflowGraph` repeatedly, and pure-Python YAML parsing.
  Fixing those in Python ([`ci-esta#445`](https://github.com/gigaverse-app/ci-esta/pull/445):
  `git cat-file --batch`, `CSafeLoader`, `WorkflowGraph` reuse) cut `ci-esta`'s own local plan from
  `3.22s → 1.39s` and a synthetic 9,655-file / 100-manifest repository from `17.5s → 4.18s`. After
  those Python fixes, a PyO3 Rust module saved only `~5 ms` on `oxc` and `~44 ms` on the 10k-file
  repository — confirming that keeping shared policy in Python with `cargo-selective` at the native
  Rust AST boundary gives the speed without maintaining duplicate policy implementations.

---

## Raw evidence appendix

### Fork benchmark runs

| Repository | PR / Event | Run ID (attempt) | Head SHA | Scenario |
| --- | --- | --- | --- | --- |
| `aviadr1/git-cliff` | [#1](https://github.com/aviadr1/git-cliff/pull/1) | [`53223874639`](https://github.com/aviadr1/git-cliff/actions/runs/53223874639) (1) | `d0ded50d2c73e11886fcca1390ae86391a9471ef` | Pre-adoption (`698s` adjusted / `637s` excl. `Check`; cold; Codecov upload failed) |
| `aviadr1/git-cliff` | [#2](https://github.com/aviadr1/git-cliff/pull/2) | [`53231135008`](https://github.com/aviadr1/git-cliff/actions/runs/53231135008) (1) | `d2a3d06c51` (merged `6ca84fba`) | Wave 1 adoption PR |
| `aviadr1/git-cliff` | [#3](https://github.com/aviadr1/git-cliff/pull/3) | [`53236574724`](https://github.com/aviadr1/git-cliff/actions/runs/53236574724) (1) | `265b56211c171f552b4bbee36e866f123f0ca367` | Wave 1 docs-only (`website/docs/index.md`) |
| `aviadr1/git-cliff` | [#4](https://github.com/aviadr1/git-cliff/pull/4) | [`53236580221`](https://github.com/aviadr1/git-cliff/actions/runs/53236580221) (1) | `d2a83874e78b1d21ac3986887b0d2011863c0708` | Wave 1 scoped Rust (`logger.rs`, cold cache) |
| `aviadr1/git-cliff` | [#4](https://github.com/aviadr1/git-cliff/pull/4) | [`53237369798`](https://github.com/aviadr1/git-cliff/actions/runs/53237369798) (1) | `b88073193a4220b46ecdc348337351db3e8d9de2` | Wave 1 repeat push (`215s`, `6/3` jobs; warm + Lint/MSRV reused) |
| `aviadr1/git-cliff` | [#5](https://github.com/aviadr1/git-cliff/pull/5) (`main`) | [`53300605606`](https://github.com/aviadr1/git-cliff/actions/runs/53300605606) (1) | `fc24da211e70c2dcc65b9f414c4e444943e63c72` | Wave 2 full `main` checkpoint (`452s`, cold test caches) |
| `aviadr1/git-cliff` | [#6](https://github.com/aviadr1/git-cliff/pull/6) | [`53300633855`](https://github.com/aviadr1/git-cliff/actions/runs/53300633855) (1) | `0354f896ee454ccd6b9b08ed4ce6c2dadb528a22` | Wave 2 docs-only (`54s` runner-s, `47s` gate) |
| `aviadr1/git-cliff` | [#7](https://github.com/aviadr1/git-cliff/pull/7) | [`53301038543`](https://github.com/aviadr1/git-cliff/actions/runs/53301038543) (1) | `1fc412a6289377593c3cf79fd4cc539490b67952` | Wave 2 warm scoped Rust (`189s` runner-s, `119s` gate) |
| `aviadr1/just` | [#1](https://github.com/aviadr1/just/pull/1) | [`53223679576`](https://github.com/aviadr1/just/actions/runs/53223679576) (1) | `507c4c2c8602d49dfd0610590156f4a30cf49563` | Pre-adoption (`131s` adjusted Linux; excl. macOS/Win) |
| `aviadr1/just` | [#2](https://github.com/aviadr1/just/pull/2) | [`53231136868`](https://github.com/aviadr1/just/actions/runs/53231136868) (1) | `2f6aada322` (merged `cf117850`) | Wave 1 adoption PR |
| `aviadr1/just` | [#3](https://github.com/aviadr1/just/pull/3) | [`53236039720`](https://github.com/aviadr1/just/actions/runs/53236039720) (1) | `232e2139466258d7fcd9b1a7a337626f564af95c` | Wave 1 docs-only (`GRAMMAR.md`) |
| `aviadr1/just` | [#4](https://github.com/aviadr1/just/pull/4) | [`53236043645`](https://github.com/aviadr1/just/actions/runs/53236043645) (1) | `588b7cf1a89646c0a96c7948b7b14110a92e5c7c` | Wave 1 positive reader control (`README.md`) |
| `aviadr1/just` | [#4](https://github.com/aviadr1/just/pull/4) | [`53236475852`](https://github.com/aviadr1/just/actions/runs/53236475852) (1) | `e614f041415af1895407dc53a25a21af02ebc463` | Wave 1 repeat push (`Pages` lane reused) |
| `aviadr1/just` | [#5](https://github.com/aviadr1/just/pull/5) | [`53236873149`](https://github.com/aviadr1/just/actions/runs/53236873149) (1) | `4423f3deeba3e3c1f7f37b82e312e1ce8874bcf9` | Wave 1 failed-first canary (`tests/lib.rs`) |
| `aviadr1/just` | [#6](https://github.com/aviadr1/just/pull/6) (`master`) | [`53299962577`](https://github.com/aviadr1/just/actions/runs/53299962577) (1) | `c51e59c55be1ce210220f39d7974524ad650b2a7` | Wave 2 full `master` checkpoint (`136s`, warm Rust caches) |
| `aviadr1/just` | [#7](https://github.com/aviadr1/just/pull/7) | [`53300135906`](https://github.com/aviadr1/just/actions/runs/53300135906) (1) | `aceabc96b6c8179ca354cecffa0cc72f4a9ced11` | Wave 2 docs-only (`52s` runner-s, `49s` gate) |
| `aviadr1/oxc` | [#1](https://github.com/aviadr1/oxc/pull/1) | [`53228625380`](https://github.com/aviadr1/oxc/actions/runs/53228625380) (1) | `0d80009b0cfe5d97803d228644cb3a5660cfdafe` | Pre-adoption cold `ubuntu-24.04` baseline (`345s`) |
| `aviadr1/oxc` | `main` push | [`53229315307`](https://github.com/aviadr1/oxc/actions/runs/53229315307) (1) | `d996b6ea` | Pre-adoption cold `ubuntu-24.04` baseline (`348s`) |
| `aviadr1/oxc` | [#2](https://github.com/aviadr1/oxc/pull/2) | [`53229462874`](https://github.com/aviadr1/oxc/actions/runs/53229462874) (1) | `5485d282be120ee7ed376f8289554ecf6910e910` | Pre-adoption cold-Rust `README.md` baseline (`420s`; pnpm only) |
| `aviadr1/oxc` | [#3](https://github.com/aviadr1/oxc/pull/3) | [`53237852711`](https://github.com/aviadr1/oxc/actions/runs/53237852711) (1) | `60f84e00a6` (merged `47f852ff`) | Wave 1 adoption PR (`main` warm: [`53239987295`](https://github.com/aviadr1/oxc/actions/runs/53239987295)) |
| `aviadr1/oxc` | [#4](https://github.com/aviadr1/oxc/pull/4) | [`53240200884`](https://github.com/aviadr1/oxc/actions/runs/53240200884) (1) | `4d8aebcda77c3e111ac0280294425ff61bf6a2ed` | Wave 1 docs-only (`README.md`) |
| `aviadr1/oxc` | [#5](https://github.com/aviadr1/oxc/pull/5) | [`53240204166`](https://github.com/aviadr1/oxc/actions/runs/53240204166) (1) | `33f1b440abe1a008c5ef6c6c18b93f7d2ad26eee` | Wave 1 scoped leaf (`oxc_minifier`, cold cache) |
| `aviadr1/oxc` | [#6](https://github.com/aviadr1/oxc/pull/6) | [`53240208570`](https://github.com/aviadr1/oxc/actions/runs/53240208570) (1) | `aa84f1e674c3b06656fe72873c4b1271a0be92ad` | Wave 1 cross-lang reader (`npm/runtime/package.json`) |
| `aviadr1/oxc` | [#7](https://github.com/aviadr1/oxc/pull/7) (`main`) | [`53301037843`](https://github.com/aviadr1/oxc/actions/runs/53301037843) (1) | `38da89521aa77dea7e78181f2f2275683aa707a5` | Wave 2 full `main` checkpoint (`513s`, cold Check & Test) |
| `aviadr1/oxc` | [#8](https://github.com/aviadr1/oxc/pull/8) | [`53301049158`](https://github.com/aviadr1/oxc/actions/runs/53301049158) (1) | `e6a5942047bdadac5c0580565b1315084a9c1b87` | Wave 2 docs-only (`54s` runner-s, `66s` gate) |
| `aviadr1/oxc` | [#9](https://github.com/aviadr1/oxc/pull/9) | [`53301806992`](https://github.com/aviadr1/oxc/actions/runs/53301806992) (1) | `57863d6ed6b3f5b65f7135a10043ae029ee22f2f` | Wave 2 warm scoped crate (`273s`, `219s` gate; every CI-esta action resolved to `9b3104f`) |

### Upstream toolkit PRs behind this rollout

- `gigaverse-app/ci-esta`: [#427](https://github.com/gigaverse-app/ci-esta/pull/427) (shared diff/dialects/sharding), [#428](https://github.com/gigaverse-app/ci-esta/pull/428) (runner-neutral native core), [#432](https://github.com/gigaverse-app/ci-esta/pull/432) (Cargo/nextest selection, sharding, doctests), [#433](https://github.com/gigaverse-app/ci-esta/pull/433) (non-Python packaging lane fix), [#434](https://github.com/gigaverse-app/ci-esta/pull/434) (`cargo-declarations --strict` CLI & guides), [#436](https://github.com/gigaverse-app/ci-esta/pull/436) (scoped Cargo check/clippy/doc/MSRV planning), [#437](https://github.com/gigaverse-app/ci-esta/pull/437) (`setup-cargo-selective@v1`, `init cargo`, live nextest streaming), [#438](https://github.com/gigaverse-app/ci-esta/pull/438) (runner-scoped lanes), [#441](https://github.com/gigaverse-app/ci-esta/pull/441) (`v1.58.0` release live on `@v1`), [#445](https://github.com/gigaverse-app/ci-esta/pull/445) (planner hotspot fixes).
- `aviadr1/cargo-selective`: [#1](https://github.com/aviadr1/cargo-selective/pull/1) (`v0.1.0` initial engine & `cargo-selective/graph/v1`), [#2](https://github.com/aviadr1/cargo-selective/pull/2) (`v0.2.0` zero-download cold graph, scoped check closures, parallel AST scan, native `insta`/`napi_build` rules, cross-platform releases).

---

## Reproduce on your own Rust repository

```bash
# 1. Scaffold a fail-closed Rust CI workflow with pinned cargo-selective v0.2.0 + cargo-nextest
ci-esta init cargo --write

# 2. Audit and scaffold conservative .gv-dependencies.yaml declarations for runtime/cross-lang readers
ci-esta cargo-declarations --scaffold
# Review, narrow real inputs (for example //README.md or //npm/runtime/**), git add, then enforce:
ci-esta cargo-declarations --strict

# 3. Inspect the pure dependency graph and scoped check/test plans locally
cargo-selective graph --format json > /tmp/graph.json
cargo-selective plan --base origin/main --format cargo-package-args
cargo-selective plan --base origin/main --format nextest-filterset

# 4. Measure any completed GitHub Actions run (writes ci-observability.md into --output-dir)
export GH_TOKEN="$(gh auth token)"
ci-esta report --repository aviadr1/oxc --run-id 53301806992 \
  --gate 'Validation gate' --output-dir /tmp/report
```

See [Rust / Cargo test selection](../rust-test-selection.md) for the full action reference,
caching guidance (`cache-workspace-crates: true`, `sccache`, per-feature `shared-key`, and
`save-if`), and sharding recipes.
