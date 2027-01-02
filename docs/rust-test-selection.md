# Rust / Cargo test selection

`ci-esta` supports first-class Cargo and `cargo-nextest` test selection, failed-first canary runs,
duration-balanced sharding, doctest reporting, and whole-lane planning without requiring Python
dependencies in the Rust repository.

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
  doctest-enabled library packages independently of `target.test`, run `cargo test --doc`, and emit
  an independent `WorkDecisionV1` (`Rust doctests`) in `ci-work-selection.json`.

## Quickstart workflow

> **Note:** Repositories pinning a `rust-toolchain.toml` file should use `dtolnay/rust-toolchain@master`
> without an explicit `toolchain:` override so the pinned toolchain is respected.

```yaml
- uses: actions/checkout@v7
  with:
    fetch-depth: 0
- uses: dtolnay/rust-toolchain@stable
- uses: taiki-e/install-action@v2
  with:
    tool: cargo-nextest, cargo-selective
- uses: Swatinem/rust-cache@v2
- id: prev
  uses: gigaverse-app/ci-esta/actions/resolve-previous-failures@v1
  with:
    artifact-pattern: cargo-test-results-*
    test-files: nextest
    output: ${{ runner.temp }}/previous-failures.txt
- id: cargo
  uses: gigaverse-app/ci-esta/actions/run-cargo-tests@v1
  with:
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

```yaml
- uses: gigaverse-app/ci-esta/actions/run-cargo-tests@v1
  with:
    full: 'true'
    archive-file: nextest-archive.tar.zst
    shard-plan: ${{ runner.temp }}/cargo-shards/shard-plan.json
    shard-index: ${{ matrix.shard }}
```
