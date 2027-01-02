# CI-esta for non-Python repositories

See the [selection and evidence policy](test-selection-policy.md) for the scenario map, tested Git identities, reruns and Python/JavaScript setup.

This optional-provider boundary is available from the current Git revision;
published 0.1.0 predates it. Install from the checkout (`pip install .`) or use
the reviewed immutable Actions revision.

CI-esta measures GitHub Actions jobs regardless of application language. Its base
Python package installs neither pytest nor pytest-selective. The hosted reporter
provides its own Python runtime; your application does not need Python dependencies.

Timing, critical-path analysis, runner estimates, completion receipts and required
validation gates work with Bun, Rust/Cargo, TypeScript, browser tests, builds and other tools.
[Evidence reuse](evidence-reuse.md) requires matching declared inputs and completed
validation, including execution scope and external identities where relevant.

For long browser suites, [resume failed or unfinished Playwright tests](../actions/test-recovery/README.md)
on a new runner against the same build. The reporter runs in Node. The recovery
CLI uses Python 3.11+ with the standard library.

## One sticky, optional providers

CI-esta owns the sticky, accounting and admission evidence. pytest-selective owns
Python dependency analysis, collection semantics and selection explanations.
Existing Python artifacts remain supported through `ci-esta[selection]`; pytest
execution tools use `ci-esta[pytest]`. The Actions reporter automatically installs
the selection extra when either legacy selection artifact input is nonempty.
For a base-only observer, set both `lane-selection-artifact` and
`test-selection-artifact` to empty strings. Existing Python callers keep their
rich sections without changing their artifact format.

A non-Python selector or admission planner can upload one JSON file as an artifact
and pass its name as `work-selection-artifact` to the reusable reporting workflow:

```json
{
  "schema_version": "ci-esta/work-selection/v1",
  "provider": "bun-checks",
  "run_id": 123,
  "run_attempt": 1,
  "head_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "input_identity": "tested merge tree identity",
  "fallback": false,
  "decisions": [
    {
      "name": "Bun unit/integration tests",
      "decision": "reused",
      "reason": "Matching completed validation for the same declared work",
      "receipt": "the completion receipt returned by resolve-lane-evidence"
    }
  ]
}
```

Use the observed source run's identity, including attempt and PR head SHA.
`run` requests execution, `unaffected` records a selector's decision, and `reused`
records prior successful validation with a matched receipt. They are distinct
from execution results. The report's actual jobs and gates determine success;
this artifact is explanatory data and never authorizes skipping work.

The schema is bounded, rejects duplicate work names and rejects skipping during
fallback. Missing, malformed, foreign-repository or mismatched-identity artifacts
cannot replace run facts; the reporter keeps timing and gates available. The
sticky explains each decision without presenting requested work as tests passed
or inventing savings without a measured comparison.

Existing saved Python reports can still be read without the optional dependency:
their original selection payloads survive JSON round trips and the sticky explains
which extra renders those details. Installing the extra restores the full view.

## Validate an adoption

Compare a successful full execution and eligible repeat on the same tested
revision and contract. Keep explicit reruns and manual/full checkpoints executing,
and verify changed inputs and missing proof execute too. Report elapsed time and
summed runner-seconds separately, including observer overhead separately. A single
pair is an observation, not a universal speedup or a billing claim.

## Rust / Cargo adoption guide

See [Rust / Cargo test selection](rust-test-selection.md) for the action inputs and sharding overview, and
[dependency declarations](dependency-declarations.md) for the portable `.gv-dependencies.yaml` format.
When adopting CI-esta in a Cargo repository:

- **Single source of truth for lanes (`"extends": "workflow"` + `lanes-config`):** Add `.github/ci-lanes.json`
  with `"extends": "workflow"` so lane planning inherits the repository's workflow jobs explicitly (especially
  important for Rust repositories that also contain Python packaging metadata such as `pypi/pyproject.toml`,
  preventing Python tooling files from distorting lane inference):

  ```json
  {
    "extends": "workflow"
  }
  ```

  Pass `lanes-config: .github/ci-lanes.json` to `resolve-lane-evidence` instead of duplicating inline
  `lane-input-paths` JSON in the workflow file. Inline path maps make the workflow graph treat those paths
  as inputs to the `plan` job—selecting every lane unnecessarily—and can drift from `.github/ci-lanes.json`.

- **Install `cargo-selective` and compose established Rust actions:** Install `cargo-selective` from GitHub
  Releases or via `taiki-e/install-action@v2` / `cargo-binstall` in both `plan` and `test` jobs, keeping
  `selector: auto` so CI-esta uses `cargo-selective/graph/v1` when present and falls back safely to the
  offline Cargo package graph without mutating `Cargo.lock`. Install `cargo-nextest` via
  `taiki-e/install-action@v2` (`tool: cargo-nextest`), and drop unmaintained `actions-rs/cargo`.

- **Audit declarations with `ci-esta cargo-declarations --strict`:** Group non-import Rust readers into one
  `.gv-dependencies.yaml` per directory rather than crowding directories with one sidecar per file, and never
  blanket-exempt `.md`. Use `inputs: []` with a mandatory `reason` and **no `kind:`** for reviewed runtime
  or TempDir readers; use `kind: content` for real non-Rust and cross-language inputs (fixtures, snapshots,
  `RustEmbed`, `//README.md`, `//CHANGELOG.md`, `//npm/runtime/**`). Run `ci-esta cargo-declarations --strict`
  in CI (with `cargo-selective` installed) to fail on undeclared `any`-scope readers, unreached `.rs`
  declarations, or crowded sidecar directories (`cargo-declarations` reads `git ls-files`, so `git add` new
  `.gv-dependencies.yaml` files before running it).

- **Honor `rust-toolchain.toml` and guard MSRV jobs:** If the repository tracks `rust-toolchain.toml`,
  `dtolnay/rust-toolchain@1.x.y` alone is overridden by `rust-toolchain.toml`, while `@stable` overrides it
  via `RUSTUP_TOOLCHAIN=stable`. On MSRV jobs, set `RUSTUP_TOOLCHAIN: 1.x.y` (or run `cargo +1.x.y ...`);
  on default jobs honoring `rust-toolchain.toml`, use `dtolnay/rust-toolchain@master` (without a `toolchain:`
  override) or the pinned version. For repositories enforcing semver + GitHub Release checks on workflow
  actions (such as `just`'s `action-versions`), use `actions-rust-lang/setup-rust-toolchain@v1`.

- **Quote `#` in YAML step names:** Always quote step names containing `#`, such as
  `- name: "PR evidence #${{ github.event.pull_request.number }} head ${{ github.event.pull_request.head.sha }}"`.
  An unquoted `#` begins a YAML comment and silently strips the PR number and head SHA required for
  ownership recovery.

- **Action output, observability & nextest JUnit contracts:**
  - Always pass `output: ${{ runner.temp }}/previous-failures.txt` to
    `gigaverse-app/ci-esta/actions/resolve-previous-failures@v1` (with `test-files: nextest`). The default
    relative path writes an untracked file inside the Git checkout, tripping `require_committed_tree` during
    conservative selection.
  - Upload `ci-work-selection.json` as its own single-file artifact for `ci-observability`
    (`work-selection-artifact`), separate from the `junit*.xml` artifact read by `resolve-previous-failures`.
  - Pass `required-gates-json: '[{"kind":"actions_job","job_name":"Validation gate"}]'` (exact keys `kind`
    and `job_name`).
  - Nextest resolves `[profile.<name>.junit] path` relative to `<store.dir>/<profile-name>` (default
    `<target-dir>/nextest/<profile-name>/junit.xml`), not relative to `output-directory`. `run-cargo-tests`
    writes a merged temporary `--config-file` containing `.config/nextest.toml` verbatim (`[store]`,
    `[test-groups]`, `[[profile.*.overrides]]`) plus `[profile.ci-esta-*]` inheriting `profile` and
    intersecting any project `default-filter` (`(<inherited>) & (<filterset>)`) without hitting nextest
    exit `96`.
  - Under `cargo-nextest 0.9.155` `flaky-result` semantics: `"pass"` emits `<flakyFailure>` without
    `<failure>` (`failures="0"`, timing-learnable); `"fail"` exits `100` with
    `<failure type="flaky failure"/>` (`failures="1"`, treated as a canary failure for
    `resolve-previous-failures` and rejected from timing learning).

- **Archive shards, compile-time paths & `Swatinem/rust-cache@v2`:** Pass `shard-plan: .../shard-plan.json`
  and `shard-index:` so shards share one partition, and scope `previous-failures` to shard `1` only.
  Nextest archives cannot rewrite compile-time `env!("CARGO_BIN_EXE_*")` or `insta`
  `env!("CARGO_MANIFEST_DIR")` paths baked into test binaries (only runtime `NEXTEST_BIN_EXE_*` is set).
  Pass `extract-to: ${{ github.workspace }}` to `run-cargo-tests@v1` on archive-consumer shard jobs (or
  switch tests to runtime `NEXTEST_BIN_EXE_*`). Restore and save `Swatinem/rust-cache@v2` only on the
  build/archive job—skip it on archive-consumer shards so `target/` stays clean and each shard avoids a
  15–30s cache download. Keep `CARGO_*` env vars (such as `CARGO_BUILD_WARNINGS`) at workflow level so
  cache keys match, and avoid overriding `.cargo/config.toml` `[target]` rustflags via `RUSTFLAGS`.

- **Doctests, `test = false` crates, `.config/nextest.toml` profiles/`test-groups` & `build.rs`:**
  `cargo-nextest` does not run doctests and does not compile `test = false` crates (such as `napi/*` or
  `tasks/*`). Enable `doctests: 'true'` on `run-cargo-tests` (auto-skips when `[lib] doctest = false`,
  otherwise emits a second `Rust doctests` decision) and keep a separate `check` lane
  (`cargo check --all-features --all-targets --locked`) that still skips on docs-only PRs. Encode CI filters
  in `.config/nextest.toml` `[profile.ci] default-filter`, serialize in-place fixture-mutating tests with
  `[test-groups]` (`max-threads = 1`), and emit `println!("cargo::rerun-if-changed=build.rs");` in
  file-independent `build.rs` scripts to prevent unnecessary rebuilds and fallback invalidations.

- **Gate resilience & fail-open lane guards:** Use `if: ${{ !cancelled() }}` on `validation-gate`
  (matching `assert_no_cancel_immune_jobs` under `cancel-in-progress: true`), paired with fail-open lane
  guards (`!cancelled() && (needs.plan.result != 'success' || fromJSON(needs.plan.outputs.lanes || '{}').<lane> != false)`).

## Measured Bun adoption

Gigaverse's TypeScript web app adopted base-only reporting and reused its local
Bun unit/integration suite while retaining lint, typechecking, build, boot smoke
and tooling checks. On head `009a692d09aa47a09d249333b94bb1eb3fabb1ec`, both runs
used tested merge `831a9718184c151351d906b012230026e4a9863d`, attempt 1, and the
same required gates:

| Run | Gate elapsed (seconds, lower is better) | Runner-seconds (lower is better) |
| --- | ---: | ---: |
| [Full 39920461926](https://github.com/gigaverse-app/gigaverse-web-app/actions/runs/39920461926) | 477 | 462 |
| [Reuse 39921494547](https://github.com/gigaverse-app/gigaverse-web-app/actions/runs/39921494547) | 227 | 219 |

This pair saved 243 runner-seconds (52.6%). The 242-second Bun step was skipped
on the repeat; the other checks executed and both gates passed. Reuse did not
renew the completion receipt. Reports were collected from the installed base
wheel without pytest or pytest-selective, and both collections were complete.

This is one rollout pair, not a general average. Run links require repository
access. It precedes the consumer's artifact-naming repair and final pin update;
[the adoption PR](https://github.com/gigaverse-app/gigaverse-web-app/pull/4255)
records final validation. These figures cover App Checks only, exclude Egress
Build Check and local report collection, and exclude superseded cancelled runs.
The report records overlapping cancelled-run cost separately. The hosted observer
runs outside validation and its overhead is reported separately in the adoption PR.
