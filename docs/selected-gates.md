# Keep required checks meaningful when test lanes are skipped

Give branch protection and the observer one stable `Validation gate`. It must
depend on every validation job, directly or through another complete gate.
The gate succeeds only when required work succeeded or a successful selector
explicitly declared a conditional lane unnecessary. A missing lane, string
`"false"`, failed planner or unexpectedly skipped metadata job is not permission
to skip work.

```mermaid
flowchart TD
  accTitle: How the validation gate judges each job
  accDescr: A job that succeeded is accepted. A job that failed, was cancelled or has no result is rejected. A skipped job is accepted only when a successful plan marked all of its lanes false, or when an accepted release-only waiver names it. The gate passes only if it accepts every job.
  job{"Result of<br/>each job"}
  job -->|"success"| ok["Accepted"]
  job -->|"failed, cancelled<br/>or missing"| no["Rejected"]
  job -->|"skipped"| planned{"Did a successful plan or<br/>release waiver allow it?"}
  planned -->|"yes"| ok
  planned -->|"no"| no
  ok --> pass["Gate passes if<br/>every job is accepted"]
  no --> fail["Gate fails"]
```

```yaml
validation-gate:
  name: Validation gate
  needs: [select-tests, tests, metadata]
  if: ${{ !cancelled() }}
  runs-on: ubuntu-latest
  steps:
    - uses: gigaverse-app/ci-esta/actions/validation-gate@v1
      with:
        needs: ${{ toJSON(needs) }}
        lanes: ${{ needs.select-tests.outputs.lanes || '{}' }}
        lane-jobs: '{"tests":["unit"]}'
```

Without test selection, pass only `needs`. Every direct prerequisite must then
succeed; a skipped, failed or cancelled job fails the gate, and no planner is
involved:

```yaml
validation-gate:
  name: Validation gate
  needs: [tests, typing]
  if: ${{ !cancelled() }}
  runs-on: ubuntu-latest
  steps:
    - uses: gigaverse-app/ci-esta/actions/validation-gate@v1
      with:
        needs: ${{ toJSON(needs) }}
```

In the lane example, `tests` must execute the complete unit lane when selected. `metadata` and
`select-tests` remain mandatory because they are not optional entries in
`lane-jobs`. A job requiring several lanes can list them all; it is optional
only when every corresponding value is the boolean `false`. The existing
`required` boolean-map input remains available for receipt-based admission.
Do not combine receipt reuse with the lane example by silently omitting jobs.

## Release-only waiver

When an early classifier job such as [`actions/release-scope`](evidence-reuse.md#early-release-please-scope-classification)
verifies a strict release-only metadata diff and skips downstream planners or test
jobs, pass its job ID, exact boolean output, and explicit list of waivable direct
prerequisites to `validation-gate`:

```yaml
validation-gate:
  name: Validation gate
  needs: [release-scope, plan, test, metadata]
  if: ${{ !cancelled() }}
  runs-on: ubuntu-latest
  steps:
    - id: gate
      uses: gigaverse-app/ci-esta/actions/validation-gate@v1
      with:
        needs: ${{ toJSON(needs) }}
        required: >-
          {"release-scope":false,"plan":true,"test":${{ needs.plan.outputs.shard-count != '0' }},"metadata":true}
        release-job: release-scope
        release-only: ${{ needs.release-scope.outputs.release-only }}
        release-waive: '["plan","test"]'
```

The release waiver works with either `required` or `lane-jobs` (never both together)
and fails closed on every unsafe configuration:

- `release-job` must be a direct prerequisite in `needs` and must finish with
  result `success` and exact `release-only: 'true'` before any job is waived.
- Only `skipped` jobs explicitly listed in `release-waive` are waived. Failed,
  cancelled, missing, or unknown job results, the classifier job itself, and
  required prerequisites outside `release-waive` are never waived.
- `steps.gate.outputs.release-only` is `'true'` only when the gate passes with
  an accepted release waiver that actually waived at least one required skipped
  job in `release-waive`; otherwise it is `'false'`. Downstream status publishers
  can read that output to publish a truthful non-reusable skip description instead
  of reusable test proof.
- When a release waiver is accepted, the action appends a truthful step summary
  listing the classifier, waived skipped jobs, and succeeded prerequisites, and
  noting that skipped jobs do not prove test or scan execution.

## Partial reruns and lane artifacts

GitHub retains successful prerequisite jobs and their outputs when you rerun a failed
job or an individual lane. For a gate that needs only the job verdicts, pass
`toJSON(needs)` directly to `validation-gate`. Each producer can verify its own
inventory and required work before it succeeds. This avoids a second download.

When a downstream job needs the files (for example, to combine coverage), include the
lane and producing attempt in the artifact name. Expose the attempt as a job output
only after a successful upload. A download by exact name then either retrieves that
producer's artifact or fails. For example, these are excerpts from two jobs:

```yaml
# In the contracts job, after its required checks
outputs:
  evidence-attempt: ${{ steps.upload.outputs.artifact-id && github.run_attempt }}
steps:
  - id: upload
    uses: actions/upload-artifact@v7
    with:
      name: contracts-${{ github.run_attempt }}
      path: ${{ runner.temp }}/contracts/
      if-no-files-found: error
```

```yaml
# In a job that needs the contracts files
needs: contracts
permissions:
  actions: read
steps:
  - uses: actions/download-artifact@v8
    with:
      github-token: ${{ github.token }}
      run-id: ${{ github.run_id }}
      name: contracts-${{ needs.contracts.outputs.evidence-attempt }}
      path: ${{ runner.temp }}/contracts/
```

Forward the producer output through `on.workflow_call.outputs` at each reusable
workflow boundary. Give each independently routed lane its own output. A matrix
cannot aggregate all its cells into a single output of the same name. For a dynamic
matrix, the [pytest example](../examples/pytest-shards/workflow.yml) scopes pool
artifacts to one producer plan and verifies the complete shard inventory after download.

A successful download establishes transport. Before accepting a lane as complete,
check its required job result and validate the checkout, inventory and completion
evidence against the producing run and attempt. Only waive a planned skip after a
successful planner explicitly selected it. In an aggregate work-selection report,
use the aggregate's run, attempt and source head. Record an earlier successful lane
as `reused` with a reference to its validated evidence and omit fresh execution
counts and durations for it. Keep the original producer report available.

On the adoption PR, rerun one producer with a successful sibling. Verify that the
gate accepts both, the report credits only the rerun lane with fresh execution, and
a missing or mismatched required artifact fails verification. A hosted run exercised
this with functional tests from attempt 2 and contract tests from attempt 1.
[GitHub rerun options](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs) · [Mobile partial rerun](https://github.com/gigaverse-app/gigaverse-mobile/actions/runs/46443069239/attempts/2)

Keep the aggregate contract synchronized with actual job routing:

```bash
ci-esta check-workflow --workflow .github/workflows/ci.yml --lanes .github/test-lanes.json
```

This static workflow validator can run even on documentation changes. Select
the real Git routing regression tests through their declared dependencies on
configuration, execution workflows, helpers and inspected inputs. A quality
job is not an exemption from test selection: unreferenced docs run zero tests.
It checks that the gate covers all workflow jobs and that its lane mapping
matches the execution conditions and configured lane names. This validator
supports the documented `fromJSON(needs.<planner>.outputs.lanes).<lane>` consumer
pattern; different admission policies need their own tests. It does not infer
conformance guarantees from a green status. A workflow with no lane conditions,
checked without `--lanes`, has a plain gate: the validator then checks only that
the gate uses the shared action with `needs: ${{ toJSON(needs) }}` and that every
job reaches it, so you can run it right after adding a `Validation gate`.

Point the completed-run observer at `Validation gate`, rather than at optional
matrix cells. Set `analyze-critical-path: true` to report the dependency path to
that stable gate. Intentional skips then remain truthful and the observer has
a well-defined completion target for both full and docs-only runs.
