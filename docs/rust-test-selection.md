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

> **Toolchain note:** `dtolnay/rust-toolchain@<version>` (for example `@1.101.0`) and `@stable` run
> `rustup default`, which a repository's `rust-toolchain.toml` overrides. `@master` requires an
> explicit `with: toolchain:` input and fails without one. On MSRV jobs in repositories that track
> `rust-toolchain.toml`, set `RUSTUP_TOOLCHAIN: 1.x.y` (or run `cargo +1.x.y ...`). For repositories
> enforcing semver + GitHub Release checks on workflow actions (such as `just`'s `action-versions`),
> use `actions-rust-lang/setup-rust-toolchain@v1`.

`cargo-selective` is currently distributed as an x86\_64 Linux tarball on
[GitHub Releases](https://github.com/aviadr1/cargo-selective/releases/tag/v0.1.0) (not yet on
crates.io). Verify the release archive's SHA-256 checksum when installing it in CI:

```yaml
- uses: actions/checkout@v7
  with:
    fetch-depth: 0
- uses: dtolnay/rust-toolchain@stable
- uses: taiki-e/install-action@v2
  with:
    tool: cargo-nextest
- name: Install cargo-selective v0.1.0
  shell: bash
  run: |
    set -euo pipefail
    tmp_dir=$(mktemp -d)
    curl -fsSL -o "$tmp_dir/cargo-selective.tar.gz" \
      "https://github.com/aviadr1/cargo-selective/releases/download/v0.1.0/cargo-selective-0.1.0-x86_64-unknown-linux-gnu.tar.gz"
    echo "eefdef929125012b4691a02b83156a65a7029ec39e5a32b5319bfab380c049fd  $tmp_dir/cargo-selective.tar.gz" | sha256sum -c -
    tar -xzf "$tmp_dir/cargo-selective.tar.gz" -C "$tmp_dir"
    install -Dm755 "$(find "$tmp_dir" -type f -name cargo-selective | head -n 1)" "$HOME/.local/bin/cargo-selective"
    echo "$HOME/.local/bin" >> "$GITHUB_PATH"
    rm -rf "$tmp_dir"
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
- **Audit declarations with `ci-esta cargo-declarations --strict`:** Put one `.gv-dependencies.yaml`
  per directory (no crowded sidecars, never blanket-exempt `.md`), declare real non-Rust or
  cross-language inputs (fixtures, snapshots, `RustEmbed`, `//README.md`, `//npm/runtime/**`) with
  `kind: content`, and declare reviewed runtime/TempDir readers with `inputs: []`, a mandatory
  `reason:`, and no `kind:`. Because `cargo-declarations` reads `git ls-files`, `git add` new
  manifests before running it. See [dependency declarations](dependency-declarations.md#start-with-the-audit).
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
