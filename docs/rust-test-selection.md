---
description: Run only the Rust tests, checks and Clippy packages a change can affect in GitHub Actions, with cargo-selective and cargo-nextest. Includes setup and measured runs.
---

# Rust / Cargo test selection

`ci-esta` supports first-class Cargo and `cargo-nextest` test selection, failed-first canary runs,
duration-balanced sharding, doctest reporting, and whole-lane planning without requiring Python
dependencies in the Rust repository.

For live GitHub Actions before-and-after measurements across `git-cliff`, `just`, and 69-crate
`oxc` (plus the 19-second overview video and `cargo-selective v0.2.0` cold-runner benchmarks), see
the [Rust CI acceleration case study](benchmarks/2027-01-02-rust-ci-acceleration.md).

## How selection works

- **Canonical test unit:** Each Cargo test target is keyed by its repository-relative root file
  (for example `crates/core/src/lib.rs` or `crates/cli/tests/integration.rs`), and individual tests
  are keyed as `<target_file>::<test_name>` for `TimingHistory` and sharding.
- **Module graph (`cargo-selective/graph/v1`):** When `cargo-selective` is installed and
  `selector: auto` (default) or `selector: module` is configured, CI-esta validates its module graph
  against `cargo metadata` and applies `.gv-dependency.yaml` declarations. Declarations satisfy
  `any`-scope unresolved reads; typed `dir`, `file`, and `package` scopes always remain in force.
- **Package fallback:** When `cargo-selective` is absent (with `selector: auto`) or `selector: package`
  is requested, CI-esta falls back to Cargo workspace metadata: normal/build/proc-macro path
  dependencies propagate transitively, while `dev-dependencies` attach directly onto each testable
  or doctest-enabled target so dev-dependencies remain non-transitive. Literal compile-time
  `include!`/`include_str!`/`include_bytes!` and `#[path = "..."]` references are scanned across
  packages; dynamic runtime file reads require `.gv-dependency.yaml` declarations (or
  `cargo-selective` in `module` precision). Without module-precision proof, unmodeled edits
  (including `.rs` files outside packages, `docs/*.md`, and deleted files) conservatively fall back
  to a full run.
- **Compile scope and archive hygiene:** Scoped runs default to `compile-scope: affected` (`-p` for
  affected packages only). Full checkpoints always use `--workspace` across every batch and shard
  so workspace feature unification is preserved. When `archive-file` is set, Cargo build flags are
  omitted and `--workspace-remap` / `--extract-to` are passed instead (`nextest list` omits
  `--extract-to` to avoid double extraction).
- **ARG_MAX-safe nextest invocation:** Filtersets and JUnit settings are written to a temporary
  `--config-file` that merges the repository's `.config/nextest.toml`, inherits from `profile`
  (default `default`), and intersects any project `default-filter` (`(<inherited>) & (<filterset>)`).
- **Flaky honesty:** `cargo-nextest` emits `<flakyFailure>`/`<flakyError>` without `<failure>` on
  flaky passes (`flaky-result = "pass"`), which are treated as passes and accepted by timing
  learning. Configured flaky failures (`flaky-result = "fail"`) and terminal rerun failures emit
  `<failure>`/`<error>` and enter `failed_files` and `resolve-previous-failures`.
- **Doctests:** `cargo-nextest` does not execute doctests. Pass `doctests: 'true'` to select
  doctest-enabled library packages independently of `target.test`, run `cargo test --doc` with
  explicit `-p` flags (so `[lib] doctest = false` crates are skipped even on full checkpoints), and
  emit an independent `WorkDecisionV1` (`Rust doctests`) in `ci-work-selection.json`. Note that
  `compile-scope: workspace` only widens `cargo-nextest` compilation (not `cargo test --doc`), and
  artifact caching such as `sccache` cannot align incompatible feature sets across separate
  invocations; when a crate's doctests rely on features enabled only by another workspace member,
  pass the required feature flags via `cargo-args` (for example `["--all-features"]`) so both steps
  compile with the same feature set, and use `sccache` to speed up repeated per-crate builds.

## Measured on three forks

<!-- chart:rust-ci -->
<picture><source media="(prefers-color-scheme: dark)" srcset="assets/charts/rust-ci-dark.svg"><img alt="Rust: CI time follows the size of the change. Runner-seconds per run, same workflow in each fork. oxc, 69 crates (full run: no Rust cache): Every job and test 513 s, One source file 273 s, Documentation edit 54 s; git-cliff, 2 crates (full run: no Rust cache for tests): Every job and test 452 s, One source file 189 s, Documentation edit 54 s; just, 3 packages (full run: warm Rust cache): Every job and test 136 s, Documentation edit 52 s. Source-file runs restored a warm Rust cache, so caching explains part of their saving." src="assets/charts/rust-ci-light.svg" width="720"></picture>
<!-- /chart -->

An edit to documentation started no Rust build or test job. An edit to one source file compiled
and tested only the crates it reaches.

<details markdown="1">
<summary>Runs, cache state and limits behind the chart</summary>

Runner-seconds add up the duration of every job that ran, including planning, the gate and the
report. Each number is one GitHub Actions run, and links to it.

| Fork | Size | Every job and test | Rust cache in that run | Documentation edit | One source file |
| --- | --- | ---: | --- | ---: | ---: |
| [`oxc`](https://github.com/aviadr1/oxc) | 69 crates | [513 s](https://github.com/aviadr1/oxc/actions/runs/53301037843) | No Rust cache | [54 s](https://github.com/aviadr1/oxc/actions/runs/53301049158) | [273 s](https://github.com/aviadr1/oxc/actions/runs/53301806992) |
| [`git-cliff`](https://github.com/aviadr1/git-cliff) | 2 crates | [452 s](https://github.com/aviadr1/git-cliff/actions/runs/53300605606) | No Rust cache for tests | [54 s](https://github.com/aviadr1/git-cliff/actions/runs/53300633855) | [189 s](https://github.com/aviadr1/git-cliff/actions/runs/53301038543) |
| [`just`](https://github.com/aviadr1/just) | 3 packages | [136 s](https://github.com/aviadr1/just/actions/runs/53299962577) | Warm Rust cache | [52 s](https://github.com/aviadr1/just/actions/runs/53300135906) | Not measured |

- **These are observed comparisons.** Selection is not the only difference between the runs.
- **Rust cache:** the `just` full run restored all four of its Rust caches. The `oxc` full run had
  none, and the `git-cliff` full run had none for its two test jobs. Against a warm full run, those
  two would save less.
- **`just`:** the four Rust jobs that the documentation edit skipped took 95 s of the 136 s. The
  other jobs changed too: planning took 25 s instead of 16 s, `Forbidden words` took 12 s instead
  of 21 s, and the report added 12 s.
- **`git-cliff`:** its `Links` job took 8 s instead of 101 s, because the fork checks only the
  files that changed. That is 93 s of the 398 s difference, and it is not Rust work.
- **Source-file runs** edited `crates/oxc_minifier/src/lib.rs` and `git-cliff/src/logger.rs`, and
  restored warm caches.
- The full runs are pushes to the default branch (`master` in `just`, `main` in the others), which
  do not run the `CI report` job. The pull request runs include its 10 to 13 seconds.
- These are single runs on forks, not averages, and runner-seconds are not billed minutes.

</details>

## Quickstart workflow

Generate a complete starter workflow with [`ci-esta init cargo`](quickstart.md#diagnose-and-scaffold-in-one-command):

```bash
ci-esta init cargo --write   # writes .github/workflows/rust-ci.yml
```

`ci-esta init cargo` reads the channel from `rust-toolchain.toml` (falling back to `stable`),
detects the default branch and `Cargo.lock` (adding `--locked` only when `Cargo.lock` exists), wires
`plan-work@v1` with `install-cargo-selective: 'true'`, adds a `check` job (`cargo check --all-targets`
falling back to `--workspace`) and a `test` job (`run-cargo-tests@v1` with
`install-cargo-selective: 'true'` and `doctests: 'true'`), uses fail-open `toJSON(...) != 'false'`
lane guards, and gates everything with `validation-gate@v1`.

> **Toolchain note:** `dtolnay/rust-toolchain@<version>` (for example `@1.101.0`) and `@stable` run
> `rustup default`, which a repository's `rust-toolchain.toml` overrides. `@master` requires an
> explicit `with: toolchain:` input and fails without one. On MSRV jobs in repositories that track
> `rust-toolchain.toml`, set `RUSTUP_TOOLCHAIN: 1.x.y` (or run `cargo +1.x.y ...`). For repositories
> enforcing semver + GitHub Release checks on workflow actions (such as `just`'s `action-versions`),
> use `actions-rust-lang/setup-rust-toolchain@v1`.

### Installing `cargo-selective` and `cargo-nextest`

Both [`plan-work`](../actions/plan-work/action.yml) and
[`run-cargo-tests`](../actions/run-cargo-tests/action.yml) accept `install-cargo-selective: 'true'`
(default `'false'` to keep `@v1` upgrades behavior-preserving for existing adopters) to install the
toolkit's pinned, SHA-256-verified `cargo-selective` `v0.2.0` binary (Linux `x86_64`/`aarch64` and
macOS `arm64`/`x86_64`) under `$RUNNER_TEMP` and prepend it to `PATH`, while preserving any
preinstalled binary and falling back to package precision on unsupported platforms or transient
download errors. `plan-work` also skips installing `cargo-selective` and Bun on full checkpoints.
`run-cargo-tests` installs `cargo-nextest` automatically via `taiki-e/install-action@v2` when
`cargo nextest --version` is missing.

If a job needs `cargo-selective` standalone (for example to run `ci-esta cargo-declarations --strict`
or custom commands), call [`setup-cargo-selective`](../actions/setup-cargo-selective/action.yml):

```yaml
- id: cargo-selective
  uses: gigaverse-app/ci-esta/actions/setup-cargo-selective@v1
  # Optional overrides: any custom version requires an explicit sha256 checksum.
  # with:
  #   version: '0.2.0'
  #   sha256: '18cd889de36cf12fcf9cd5f65cc5b9d08d73c1b3af70eab792f0bea4e84dbb68'
```

`setup-cargo-selective` exposes `available` (`'true'` or `'false'`) and `version` outputs, hard-fails
on a SHA-256 mismatch or a custom `version` without `sha256`, and warns with `available=false` on
platforms without a published binary.

Minimal test job steps:

```yaml
- uses: actions/checkout@v7
  with:
    fetch-depth: 0
- uses: dtolnay/rust-toolchain@stable
- uses: Swatinem/rust-cache@v2
  with:
    shared-key: test
    cache-workspace-crates: true
    save-if: ${{ github.ref == 'refs/heads/main' }}
- id: prev
  uses: gigaverse-app/ci-esta/actions/resolve-previous-failures@v1
  with:
    artifact-pattern: cargo-test-results-*
    test-files: nextest
    output: ${{ runner.temp }}/previous-failures.txt
- id: cargo
  uses: gigaverse-app/ci-esta/actions/run-cargo-tests@v1
  with:
    base: ${{ needs.plan.outputs.selection-base }}
    install-cargo-selective: 'true'
    profile: ci  # requires [profile.ci] in .config/nextest.toml; omit to use `default`
    previous-failures: ${{ steps.prev.outputs.failures-file }}
    doctests: 'true'
- if: always()
  uses: actions/upload-artifact@v7
  with:
    name: cargo-test-results-${{ github.run_attempt }}
    path: ${{ runner.temp }}/cargo-test-selection/junit-*.xml
    if-no-files-found: ignore
- if: always()
  uses: actions/upload-artifact@v7
  with:
    name: cargo-work-selection
    path: ${{ runner.temp }}/cargo-test-selection/ci-work-selection.json
    if-no-files-found: ignore
```

## Adoption checklist and pitfalls

- **Single source of truth for lanes (`lanes-config`):** When using `resolve-lane-evidence` with
  `lanes-config: .github/ci-lanes.json` (instead of duplicating inline `lane-input-paths` JSON in
  the workflow file, which causes the workflow graph to treat those paths as inputs to `plan` and
  can drift), define explicit `global_inputs` and closed per-lane `inputs` (required by
  `parse_lanes_config`; omitting `lanes` or `global_inputs` fails closed with no evidence reuse):

  ```json
  {
    "extends": "workflow",
    "global_inputs": [
      "Cargo.toml",
      "Cargo.lock",
      "rust-toolchain.toml",
      ".cargo/**",
      ".config/nextest.toml",
      ".github/ci-lanes.json",
      ".github/workflows/ci.yml"
    ],
    "lanes": {
      "check": {
        "inputs": ["build.rs", "crates/**", "src/**", "tests/**"]
      },
      "rust": {
        "inputs": ["build.rs", "crates/**", "src/**", "tests/**"]
      }
    }
  }
  ```

  Include any additional target directories (`benches/**`, `examples/**`) and external fixture or
  cross-language inputs (such as `config/**` or `npm/runtime/**`) read by builds or tests, or keep
  whole-tree evidence until the closed input set is verified.

- **Fail-open lane guards and gate condition:** GitHub Actions coerces both `null` and `false` to
  `0`, so `fromJSON(needs.plan.outputs.lanes || '{}').rust != false` evaluates to `false` and
  **skips** the job when a lane key is missing. Always compare the serialized JSON string:
  `if: ${{ !cancelled() && (needs.plan.result != 'success' || toJSON(fromJSON(needs.plan.outputs.lanes || '{}').rust) != 'false') }}`.
  Use `if: ${{ !cancelled() }}` on `validation-gate` (matching `assert_no_cancel_immune_jobs` under
  `cancel-in-progress: true`).
- **Audit and scaffold declarations with `ci-esta cargo-declarations`:** Run
  `ci-esta cargo-declarations --scaffold` to print conservative per-directory
  `.gv-dependencies.yaml` templates (`inputs: ["//**"]`, `kind: content`) annotated with
  `# file:line: detail` comments. Scaffolded templates never emit `inputs: []`; review each reader
  and narrow `inputs` to the actual fixtures, snapshots, `RustEmbed` paths, or cross-language files
  (`//README.md`, `//npm/runtime/**`), using `inputs: []` with a mandatory `reason:` and no `kind:`
  only after reviewing that a runtime/TempDir reader has no repository inputs. Put one
  `.gv-dependencies.yaml` per directory (no crowded sidecars, never blanket-exempt `.md`), `git add`
  new manifests before auditing (since `cargo-declarations` reads `git ls-files`), and enforce
  `ci-esta cargo-declarations --strict` in CI. See
  [dependency declarations](dependency-declarations.md#start-with-the-audit).
- **Quote `#` in YAML step names:** Always quote
  `- name: "PR evidence #${{ github.event.pull_request.number }} head ${{ github.event.pull_request.head.sha }}"`;
  an unquoted `#` starts a YAML comment and strips the PR number and head SHA needed for ownership
  recovery.
- **Action outputs, observability, and nextest JUnit paths:** Always pass
  `output: ${{ runner.temp }}/previous-failures.txt` to `resolve-previous-failures` (the default
  relative path creates an untracked file in the checkout and trips `require_committed_tree`). Upload
  `ci-work-selection.json` as its own single-file artifact separate from `junit*.xml`, and pass
  `required-gates-json: '[{"kind":"actions_job","job_name":"Validation gate"}]'`. Pass `profile: ci`
  on `run-cargo-tests` (and on `plan-cargo-shards` when sharding, because a profile mismatch is
  rejected) only when `.config/nextest.toml` defines `[profile.ci]`; otherwise omit `profile:` to
  use `default`. Nextest
  resolves `[profile.<name>.junit] path` relative to `<store.dir>/<profile-name>` (default
  `<target-dir>/nextest/<profile-name>/junit.xml`).
- **Doctests, `test = false` crates, `[test-groups]`, and `build.rs`:** `cargo-nextest` does not run
  doctests and does not compile `test = false` targets (such as `napi/*` or `tasks/*`). Enable
  `doctests: 'true'` on `run-cargo-tests` and keep a separate `check` lane
  (`cargo check --all-features --all-targets --locked`) that still skips on docs-only PRs. Serialize
  in-place fixture-mutating tests with `.config/nextest.toml` `[test-groups]` (`max-threads = 1`),
  and emit `println!("cargo::rerun-if-changed=build.rs");` in file-independent `build.rs` scripts.

## Rust caching best practices

- **Multi-crate workspaces (`cache-workspace-crates: true` or `sccache`):** `Swatinem/rust-cache@v2`
  defaults to `cache-workspace-crates: false`, which deletes every workspace crate's `.rmeta` and
  `.rlib` artifacts before saving so even a warm cache hit rechecks every workspace member. For
  multi-crate workspaces, set `cache-workspace-crates: true`, or adopt `sccache` backed by
  `actions/cache`: because `sccache` caches per-`rustc`-invocation outputs rather than a single
  `target/` fingerprint tree, it hits across `-p <subset>` scoped PR runs even when unselected
  workspace members would otherwise shift Cargo's unified feature hash.
- **Avoid throwaway PR cache uploads (`save-if`):** Pass
  `save-if: ${{ github.ref == 'refs/heads/main' }}` (or your default branch) to
  `Swatinem/rust-cache@v2` so PR runs restore from the warm default-branch cache without spending
  runner seconds uploading single-PR caches that other PRs cannot read.
- **Separate `shared-key` per job and feature profile:** Never share one `target/` cache across
  incompatible feature sets (for example `--all-features` and `--no-default-features`) or between
  `check` and `test` jobs. Give each job or matrix profile its own `shared-key` (such as `check`,
  `test-all-features`, `test-no-default-features`) to keep archive sizes small and restore fast.
- **Keep `RUSTFLAGS` and `CARGO_*` consistent:** Define `RUSTFLAGS` and `CARGO_*` environment
  variables at workflow level rather than per job so cache keys stay aligned across runs.

## Duration-balanced sharding

Use [`plan-cargo-shards`](../actions/plan-cargo-shards/action.yml) in a planning job to partition
tests listed by `cargo nextest list --message-format json` across `N` shards using learned
`TimingHistory` observations and emit a portable `shard-plan.json` alongside `shard-1.toml` ..
`shard-N.toml` tool configs. Upload the shard directory as an artifact and pass `shard-plan` +
`shard-index` to [`run-cargo-tests`](../actions/run-cargo-tests/action.yml) in each matrix job so
every shard verifies its exact pre-planned cases without re-partitioning:

```yaml
- id: shards
  uses: gigaverse-app/ci-esta/actions/plan-cargo-shards@v1
  with:
    shards: 4
    archive-file: nextest-archive.tar.zst
    timing-history: ${{ runner.temp }}/cargo-timings.json
    output-directory: ${{ runner.temp }}/cargo-shards
```

In each matrix shard job (after downloading the `cargo-shards` artifact into `${{ runner.temp }}/cargo-shards`):

- Pass `extract-to: ${{ github.workspace }}` when tests bake compile-time `env!("CARGO_BIN_EXE_*")`
  or `insta` `env!("CARGO_MANIFEST_DIR")` paths (nextest archives only set runtime
  `NEXTEST_BIN_EXE_*`).
- Restore and save `Swatinem/rust-cache@v2` only on the build/archive job—skip it on archive-consumer
  shard jobs so `target/` stays clean and shards skip redundant cache downloads. Keep `CARGO_*` env
  vars at workflow level for consistent cache keys and avoid overriding `.cargo/config.toml`
  `[target]` flags via `RUSTFLAGS`.
- Scope `previous-failures` to shard `1` only (`matrix.shard == 1 && steps.prev.outputs.failures-file || ''`).

```yaml
- uses: gigaverse-app/ci-esta/actions/run-cargo-tests@v1
  with:
    full: 'true'
    archive-file: nextest-archive.tar.zst
    extract-to: ${{ github.workspace }}
    shard-plan: ${{ runner.temp }}/cargo-shards/shard-plan.json
    shard-index: ${{ matrix.shard }}
    previous-failures: ${{ matrix.shard == 1 && steps.prev.outputs.failures-file || '' }}
```
