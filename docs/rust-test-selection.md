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
  against `cargo metadata` and applies `.gv-dependency.yaml` declarations. Any reachable unresolved
  `any`-scope reader without a declaration triggers conservative full-workspace execution.
- **Package fallback:** When `cargo-selective` is absent (with `selector: auto`) or `selector: package`
  is requested, CI-esta falls back to Cargo workspace metadata: normal/build/proc-macro path
  dependencies propagate transitively, while `dev-dependencies` attach directly onto each testable
  target (`lib`, `proc-macro`, `bin`, `test`, `example`, `bench`) so dev-dependencies remain
  non-transitive.
- **Compile scope and archive hygiene:** Scoped runs default to `compile-scope: affected` (`-p` for
  affected packages only). Full checkpoints always use `--workspace`. When `archive-file` is set,
  Cargo build flags are omitted and `--workspace-remap` / `--extract-to` are passed instead.
- **ARG_MAX-safe nextest invocation:** Filtersets and JUnit settings are written to a temporary
  `--tool-config-file` inheriting from `profile` (default `default`) rather than replacing
  `.config/nextest.toml`.
- **Flaky honesty:** JUnit testcases marked with `<flakyFailure>` or `<flakyError>` (including
  `cargo-nextest >= 0.9.131` with `flaky-fail-status = "failure"`) are treated as flaky passes;
  only terminal `<failure>`/`<error>` entries enter `failed_files` and `resolve-previous-failures`.
- **Doctests:** `cargo-nextest` does not execute doctests. Pass `doctests: 'true'` to run
  `cargo test --doc` for affected doctest-enabled library packages and emit a second
  `WorkDecisionV1` (`Rust doctests`) in `ci-work-selection.json`.

## Quickstart workflow

```yaml
- uses: actions/checkout@v7
  with:
    fetch-depth: 0
- uses: Swatinem/rust-cache@v2
- id: prev
  uses: gigaverse-app/ci-esta/actions/resolve-previous-failures@v1
  with:
    artifact-pattern: cargo-test-results-*
    test-files: nextest
- id: cargo
  uses: gigaverse-app/ci-esta/actions/run-cargo-tests@v1
  with:
    previous-failures: ${{ steps.prev.outputs.failures-file }}
    doctests: 'true'
```

## Duration-balanced sharding

Use [`plan-cargo-shards`](../actions/plan-cargo-shards/action.yml) to partition tests listed by
`cargo nextest list --message-format json` across `N` shards using learned `TimingHistory`
observations and emit ready-to-run `shard-1.toml` .. `shard-N.toml` tool configs:

```yaml
- id: shards
  uses: gigaverse-app/ci-esta/actions/plan-cargo-shards@v1
  with:
    shards: 4
    archive-file: nextest-archive.tar.zst
    timing-history: /tmp/cargo-timings.json
```
