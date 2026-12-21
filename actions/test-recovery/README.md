# Resume a failed or interrupted Playwright run

Use `test-recovery` when your GitHub Actions job takes a long time and a
second attempt can safely reuse individual test results from the **same commit
and deployment**. Playwright is the only supported runner today.

Suppose a runner times out after 97 of 100 checkout tests pass. One failed
and two never finished. With a saved checkpoint, the next job runs **three
tests**. If you rerun only the failed test and it passes, the suite stays
red until the other two finish.

## Choose the right retry

| What happened? | What to do |
| --- | --- |
| A case flaked and Playwright is still running | Use Playwright’s built-in `retries`. No recovery action needed. |
| The job ended and a new runner can reuse the same build and test plan | Restore the checkpoint and use `resume`. |
| You pushed a fix | Start a new plan. [Failed-first](../../docs/failed-first.md) can prioritize earlier failures on a new commit. |
| The deployment, flags, test data or test selection changed | Run fresh. A URL like `https://dev.example.com` can serve many builds. |
| Tests depend on earlier cases mutating shared state, or setup dominates the runtime | Prefer a full rerun. Recovery does not recreate browser sessions or fixture state. |

## Who owns what?

- **Playwright** discovers and runs cases, manages workers and fixtures, and
  performs retries inside one invocation. Its reporter API provides case
  outcomes. Its native `--test-list` option accepts the next selection.
- **CI-esta** carries results across attempts. It checks that the saved plan
  belongs to the expected revision and target, selects cases, merges outcomes
  and checks the **whole original plan**. The Playwright adapter translates
  between those decisions and Playwright’s case names, statuses and selectors.
- **Your workflow** chooses the deployment, invokes Playwright and decides
  which artifact to trust. It saves the checkpoint even on a failed job,
  restores it on a new runner and keeps setup and cleanup failures blocking.

The action only exposes two file paths. Adding `uses:` alone will neither
run tests nor change what GitHub’s **Re-run failed jobs** button does.

## Wire it into one job

Start with a job that already runs Playwright. Use Node 22+, Python 3.11+ and
a Playwright version with `--test-list` (tested with 1.63). Keep the same
project, filters and test configuration across attempts. Use one state file
per Playwright invocation, shared by its workers. Independent matrix jobs
need distinct artifact names and separate checkpoints.

### 1. Add the reporter

In `playwright.config.ts`, append the reporter to the reporters you already
use. A command-line `--reporter` overrides the configured list.

```ts
import { defineConfig } from "@playwright/test";

const recovery = process.env.CI_ESTA_TEST_REPORTER;

export default defineConfig({
  reporter: recovery ? [["line"], [recovery]] : [["line"]],
});
```

### 2. Save the first attempt and resume the next one

The following steps go **after checkout, dependency installation and browser
setup** in one Linux job. Assume an earlier step named `target` exposes
`outputs.id` for the immutable build the tests actually use. Replace that
expression with your own build identity. Use `github.sha` only if it is the
revision you checked out. If the deployment can move, verify it again before
publishing results and discard the checkpoint if it changed.

This example uses GitHub's rerun button to retrieve only the preceding
attempt from the same workflow run. It assumes one suite per run and that
the preceding attempt uploaded its state. If no trusted checkpoint exists,
start a fresh workflow run.

```yaml
- id: recovery
  uses: gigaverse-app/ci-esta/actions/test-recovery@v1

- name: Identify the preceding attempt
  id: prior
  if: github.run_attempt > 1
  run: echo "attempt=$((GITHUB_RUN_ATTEMPT - 1))" >> "$GITHUB_OUTPUT"

- name: Restore the preceding checkpoint
  if: github.run_attempt > 1
  uses: actions/download-artifact@v8.0.2
  with:
    name: playwright-${{ github.run_id }}-${{ steps.prior.outputs.attempt }}
    path: ${{ runner.temp }}/prior

- name: Run Playwright and verify the original suite
  shell: bash
  env:
    CI_ESTA_TEST_REPORTER: ${{ steps.recovery.outputs.reporter }}
    RECOVERY_CLI: ${{ steps.recovery.outputs.cli }}
    CI_ESTA_TEST_REVISION: ${{ github.sha }}
    CI_ESTA_TEST_TARGET: ${{ steps.target.outputs.id }}
    CI_ESTA_TEST_STATE: ${{ runner.temp }}/state.json
  run: |
    set -euo pipefail
    : "${CI_ESTA_TEST_TARGET:?Missing immutable build identity}"
    args=()
    if (( GITHUB_RUN_ATTEMPT > 1 )); then
      export CI_ESTA_TEST_PREVIOUS="$RUNNER_TEMP/prior/state.json"
      list="$RUNNER_TEMP/remaining.txt"
      python3 "$RECOVERY_CLI" --previous "$CI_ESTA_TEST_PREVIOUS" --mode resume --output "$list"
      if [[ ! -s "$list" ]]; then
        echo "No outstanding cases. Check the previous job for setup or cleanup failures and start fresh."
        exit 1
      fi
      args+=(--test-list "$list")
    fi
    npx playwright test "${args[@]}"
    python3 "$RECOVERY_CLI" --check "$CI_ESTA_TEST_STATE"

- name: Save this attempt's checkpoint
  if: always()
  uses: actions/upload-artifact@v7.0.2
  with:
    name: playwright-${{ github.run_id }}-${{ github.run_attempt }}
    path: ${{ runner.temp }}/state.json
    if-no-files-found: warn
    retention-days: 7
```

The reporter writes the inventory before execution and updates the JSON
atomically as cases run. Leave time for upload before the job timeout.
A lost runner may never upload a file. Never restore an untrusted PR’s
artifact in a privileged job. Keep credentials out of case names and target
labels because they appear in the artifact and job summary.

### 3. Check a real retry

Make one independent test fail and let another pass. Save the checkpoint,
then rerun against the identical build. The job summary should show the
earlier pass and only the failed case should execute again. A skip or an
interruption cannot clear that failure. Change the target ID as a negative
control and confirm that the CLI refuses to select any tests.

## Select a different subset

Change `--mode resume` in the example to choose what to run. Keep
`CI_ESTA_TEST_PREVIOUS` set for Playwright so unselected outcomes survive.

| Mode | Cases selected |
| --- | --- |
| `resume` | Failed, timed out and unfinished cases |
| `failed` | Failed or timed out cases |
| `unfinished` | Cases interrupted or never completed |
| `selected --ids tc_0123456789abcdef` | Exact case IDs copied from the job summary, separated by commas |

The CLI reads the expected revision and target from the two environment
variables above or from `--revision` and `--target`. Always supply both.
It rejects mismatches, corrupt state, empty inventories, unknown IDs and
selectors that Playwright cannot represent exactly. Never substitute an
unfiltered command when selection fails.

`--check` succeeds only when the merged plan is nonempty, the runner
finished successfully and no failed, timed out or unfinished cases remain.
An intentional skip with no earlier failure is allowed. An empty retry list
alone does not prove the job succeeded.
