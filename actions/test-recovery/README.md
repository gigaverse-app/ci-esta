# Test run recovery

Use Node 22+ and Python 3.11+ for the Playwright reporter and CLI for per-test incremental state
tracking, context-bound recovery list generation (`--test-list`), and merged
outcome verification.

## Action usage

Install the action once in a job to obtain absolute paths to the Playwright
reporter and CLI entry point:

```yaml
- id: recovery
  uses: gigaverse-app/ci-esta/actions/test-recovery@v1
```

### Outputs

| Output | Description |
| --- | --- |
| `reporter` | Absolute path to `reporter.mjs` (Playwright-compatible custom reporter). |
| `cli` | Absolute path to `recover.py` (recovery list generator and `--check` verifier). |

## Playwright integration

Append `steps.recovery.outputs.reporter` to existing Playwright reporters in
`playwright.config.ts` when enabled:

```ts
reporter: [
  ["html", { outputFolder: "test-results/html-report" }],
  ["line"],
  ...(process.env.CI_ESTA_TEST_REPORTER
    ? [[process.env.CI_ESTA_TEST_REPORTER]]
    : []),
],
```

### Reporter environment variables

| Variable | Required | Description |
| --- | --- | --- |
| `CI_ESTA_TEST_STATE` | Yes | Absolute path for the incrementally updated JSON state file. |
| `CI_ESTA_TEST_REVISION` | Yes | Exact tested Git SHA (40- or 64-char lowercase hex). |
| `CI_ESTA_TEST_TARGET` | Yes | Single-line deployment identity (for example, `dev-<deployed-build-sha>`). |
| `CI_ESTA_TEST_PREVIOUS` | No | Prior state JSON file for the exact same revision and target. Preserves prior passes and retains unselected failures/unfinished cases. |
| `GITHUB_STEP_SUMMARY` | No | Standard GitHub Actions summary file; receives a sanitized per-case Markdown table including stable testcase IDs. |

Use the same checkout revision and immutable deployment ID on both attempts.
A stable URL alone does not identify a build. Only reuse a result from a trusted
workflow whose deployment stayed unchanged. Never put credentials in case titles
or target labels. Raw logs, stacks and attachments are excluded.

## Recovery CLI

Generate a Playwright `--test-list` file from a prior state artifact:

```bash
python3 "$RECOVERY_CLI" \
  --previous /abs/path/previous-state.json \
  --output /abs/path/recovery-list.txt \
  --mode resume \
  --revision "$CI_ESTA_TEST_REVISION" --target "$CI_ESTA_TEST_TARGET"
```

- `failed`: selects cases with outcome `failed` or `timedOut`.
- `unfinished`: selects cases with outcome `unfinished` (never finished or interrupted).
- `resume`: selects the union of `failed`, `timedOut`, and `unfinished`.
- `selected`: selects the exact comma-separated testcase IDs in `--ids` (fails closed on missing or unknown IDs).

`--revision` and `--target` default to `CI_ESTA_TEST_REVISION` and
`CI_ESTA_TEST_TARGET` when set in the environment. Any revision/target mismatch,
missing/corrupt state file, empty case inventory, or unrepresentable
`--test-list` title fails closed with a non-zero exit code.

### Verify merged completeness

```bash
python3 "$RECOVERY_CLI" --check /abs/path/state.json \
  [--revision "$CI_ESTA_TEST_REVISION"] \
  [--target "$CI_ESTA_TEST_TARGET"]
```

Skip Playwright for an empty list and verify the previous state directly. A previously failing case that skips or is interrupted on retry stays failed until it passes.

Exits `0` only when the state file is valid, matches any provided revision and
target, completed cleanly (`runStatus === "passed"`), contains at least one
case, and has zero remaining `failed`, `timedOut`, or `unfinished` cases.

## Guarantees and invariants

- **I1 (Stable case IDs):** Case IDs (`tc_<16 hex>`) hash canonical
  `[project, posixFile, titlePath]` and do not depend on source line numbers or
  OS path separators.
- **I2 (No false green):** Both the reporter (`onEnd` status override) and
  `recover.py --check` fail when unselected failures or unfinished cases remain
  in the merged state, even if the re-executed subset passed.
- **I3 (Fail-closed evidence):** Missing, truncated, schema-mismatched, or
  internally inconsistent state files (mismatched IDs, counts, or completeness
  flags) are rejected.
- **I4 (Context binding):** Prior evidence from a different revision SHA or
  deployment target is refused by both the CLI and reporter before tests run.
- **I5 (Lossless `--test-list`):** Entries always include an explicit
  `[project]` prefix and `›` (`\u203A`) separator so titles containing `>` or
  regex metacharacters and filenames starting with `[` match cleanly; tokens
  that Playwright's `loadTestList` cannot parse losslessly fail closed.
- **I6 (Atomic incremental writes):** Every state and list write goes to a
  sibling temporary file and atomically renames over the destination.
