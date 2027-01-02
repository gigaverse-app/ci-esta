# Reuse successful GitHub Actions jobs safely

See the [selection and evidence policy](test-selection-policy.md) for the scenario map, tested Git identities, reruns and Python/JavaScript setup.

A skipped job is not proof that its work passed. CI-esta reuses a lane only when a prior successful job carries a matching completion receipt. The receipt binds the tested inputs, the execution context and a receipt-format version. It does not bind CI-esta's own code: a CI-esta release does not make an earlier pass of your inputs untrue, so `v1` moving keeps your proof. A change in what a receipt means bumps the format and retires old receipts. An unavailable API or uncertain proof runs more work.

## Lane selection vs. lane reuse

PR sticky reports distinguish three different ways CI avoids redundant work. Confusing them makes Push #1 look broken when it is working as designed:

| Mechanism | Shown as | When it fires | What it proves |
| --- | --- | --- | --- |
| **Lane selection** (`plan-work` / `plan-lanes`) | **Skipped** | Push #1+ whenever a lane's inputs are untouched by the PR diff | The diff does not reach that lane; affected lanes still run fresh (`0 reused` on Push #1 is expected!) |
| **Lane reuse** (`resolve-lane-evidence`) | **Rested / Reused** | Push #2+ after editing an unrelated lane (with per-lane `lanes-config`), rebases/recreated merges with unchanged inputs, or retries after another lane failed | A prior passing run of that lane already proved the exact same declared inputs with a matching completion receipt |
| **Post-merge default-branch reuse** (`reuse-after-merge: 'true'`) | **Rested / Reused** on `push` to `main` | First-attempt push to the default branch after merging a passing PR | The merged PR's passing lane receipts already proved the exact landed inputs (requires the YAML-quoted `PR evidence #...` marker and `pull-requests: read`) |

## Use the whole tree, and usually stop there

Bind the whole tree. The job then rests when the same code comes back: a retry on a new
commit, a moved tag, a rebuilt merge, or a merge that leaves the same files. Nobody has to
list what the job reads, so nothing can be forgotten. This is the finished setup for most
repositories, not a first step.

Narrowing the inputs usually adds little once affected-test selection works, because most
pushes change something the remaining jobs really use. In five repositories, all with test
selection, it would have saved 8 to 26 runner minutes each over two to four weeks. One rule
that was too loose would have hidden three real failures.

Before you narrow the inputs of a job:

1. **Price it.** Multiply the runner minutes you would save by the runner's price, and look
   at how many seconds earlier the pull request would go green.
2. **Decide whether that is worth a day of work.** If it is not, stop here.
3. **Replay your past runs.** Look at every failure the narrower list would have hidden. One
   is too many. A replay with none does not prove the list is complete, so keep scheduled
   full runs.

The base commit belongs in a receipt only when the job reads it, for example to lint a
diff. When a job runs selected tests, bind the selected files with `execution-context`.

### Set it up

Discovery searches a complete PR-scoped metadata index and reads candidate jobs
lazily. The [discovery policy](evidence-discovery.md) explains source selection,
chronology, listing-lag recovery, cross-source refusal barriers and API failure
handling. It does not discard valid proof merely because ten other runs preceded it.

Use `gigaverse-app/ci-esta/actions/resolve-lane-evidence@v1` with a `lanes` JSON map of output keys to exact job names. Omitting `input-paths` binds the merged tree, base commit, and head tree. Recreated merge commits can match; changed inputs cannot.

Record the returned `receipt` as the name of a final successful step in each lane. It must run only after every required check succeeds. Never use `if: always()` or `continue-on-error` on that completion step. A planner's success is not a test result.

```yaml
# In your existing planner, after checkout:
- uses: gigaverse-app/ci-esta/actions/resolve-lane-evidence@v1
  id: evidence
  with:
    lanes: '{"tests":"Tests"}'

# In the Tests job, after all tests and required checks:
- name: ${{ needs.plan.outputs.receipt || 'Uncached validation completed' }}
  run: 'true'
```

Forward `steps.evidence.outputs.receipt` and `steps.evidence.outputs.reused` as planner job outputs. Admit the test job with:

```yaml
if: ${{ !cancelled() && (needs.plan.result != 'success' || !fromJSON(needs.plan.outputs.reused || '{}').tests) }}
```

The planner-failure branch is essential: missing evidence runs tests. Use the [complete dogfood workflow](../.github/workflows/ci.yml) as a working example of outputs, admission, receipts and an aggregate gate.

## Explain the plan on a pull request

Give the resolver the planner's exact Actions display name with `planner-job`
(for example, `Evidence plan`). The default is the job ID, which works when
the job has no separate display name. Multiple resolvers with distinct lane maps
can run in the same workflow attempt. Each uploads `lanes.json` in
`ci-esta-lanes-<workflow>-<hash>-<attempt>` (where `<hash>` is the 12-hex
SHA-256 prefix of the `lanes` input) even when reuse is disabled or selection
is empty. A workflow name like `Unit tests` becomes `Unit-tests`. The reader
merges all verified lane artifacts for the run (and still accepts legacy
unsuffixed `ci-esta-lanes-<workflow>-<attempt>` artifacts). A missing upload
leaves reasons unavailable.

The report stores checked explanations in `extensions["ci-esta/lanes/v1"]`.
An execute decision means the resolver found no usable proof. GitHub may still
skip that job. A reused decision needs independent verification against the
existing `ci-esta/reuse/v1` measurements and source jobs. Older readers ignore
the separate file. A job that attested to child work cannot tell us how long
those children took.

The [CI workflow](../.github/workflows/ci.yml) publishes one comment in stages.
For same-repository PRs, give only the reporting jobs PR write access. Pass
the PR head SHA and number to `actions/ci-observability`. Run `sticky-phase: start` independently and `sticky-phase: plan` after the planner.
Pass `required-gates-json` (with `actions_job` selectors) to those jobs so the
start and plan updates can say how long earlier passing runs took to those checks;
without job names, or with a `commit_status` selector, they say `No prediction yet`. Those two calls only update the comment. Leave the input
empty for a full report. A reporter inside
the measured run identifies itself by GitHub check ID, falling back to a
unique active runner when the ID is absent. If needed, `publisher-job`
overrides detection with an exact unique job display name.

Give **every writer** the same job concurrency group
`ci-esta-publish-${{ github.repository }}-${{ github.event.pull_request.number }}`
and `cancel-in-progress: false`. The [completed-run observer](../.github/workflows/observe-ci.yml)
uses the same PR number from the source run via the reusable report workflow.
Keep that observer to cover cancellation and forks. Never execute fork code
in a privileged observer. No validation job should depend on a publisher.

## Declared execution inputs

When one job conditionally runs different sets of work, pass that selection as
`execution-context`. For example, a Django job that runs library tests, integration
tests, or both can pass the normalized JSON `{"library":true,"integration":false}`.
An identical Git tree alone does not establish that the same tests ran. Context
values are compared exactly; produce them deterministically and include every
runtime choice that changes the required validation.

Keep the job name stable across these contexts. A later failure of that job
conservatively revokes older proof, including a failure with a different context
or head. This prevents a broader failed suite from being hidden by an older
narrower pass, and the reverse. Missing context defaults to the existing receipt
behavior for jobs whose complete work is fixed by their declared Git inputs.

The optional `input-paths` array binds exact repository-relative files or directories instead of the entire tree. Include source, tests, workflows, setup scripts, lockfiles, configuration, generated-input sources, and pinned tools that can affect the verdict. Globs, absolute paths and ambiguous path segments are rejected when using `input-paths` alone.

### Per-lane inputs (`lanes-config`, `lane-input-paths`, and `receipts`)

When a workflow runs independent lanes (such as `studio`, `site`, `python`, `e2e`, and `docker`),
a single shared `input-paths` list ties every lane to one receipt, so an edit inside one lane
invalidates unrelated lanes and duplicates path lists from `.github/ci-lanes.json`.

Pass `lanes-config` and/or `lane-input-paths` to compute a dedicated receipt per lane:

- **`lanes-config`**: optional repository-relative path to a lane config JSON file (for example
  `.github/ci-lanes.json`), read from the immutable tested commit. Each lane binds explicit closed
  `global_inputs` plus its own `lanes.<lane>.inputs`. Lanes declaring test-discovery `roots` (which
  expand transitively through imports), `unaffected_by`, dynamic `rules`, or `extends` without
  explicit `global_inputs` fail closed so production source or workflow edits can never be missed.
- **`lane-input-paths`**: optional JSON object mapping each lane key to an array of
  repository-relative paths or globs (such as `frontend/studio/**` or `Dockerfile`). When combined
  with `lanes-config` or `input-paths`, patterns are merged (`global_inputs` + `input-paths` + lane
  inputs).
- **`receipts` output**: JSON object mapping each lane key to its completion step receipt name
  (`{"docker":"Validated inputs ...","studio":"Validated inputs ..."}`). Omitting both
  `lanes-config` and `lane-input-paths` preserves the exact existing single `receipt` output (and
  populates `receipts` with that same shared receipt for every lane key).

Each lane resolves its prior passing proof independently against its own receipt and declared
inputs, and records its own entry from `needs.plan.outputs.receipts`:

```yaml
# In your planner job, after checkout:
- uses: gigaverse-app/ci-esta/actions/resolve-lane-evidence@v1
  id: evidence
  with:
    lanes: '{"studio":"Studio","docker":"Docker"}'
    lanes-config: .github/ci-lanes.json
    # Optional inline additions/overrides merged with global_inputs / input-paths:
    # lane-input-paths: '{"docker":["render.yaml"]}'

# Forward steps.evidence.outputs.receipts and steps.evidence.outputs.reused as job outputs.
# In the Docker job, after all required checks succeed:
- name: ${{ fromJSON(needs.plan.outputs.receipts || '{}').docker || 'Uncached validation completed' }}
  run: 'true'
```

Per-lane resolution fails closed whenever inputs cannot be proven: a missing, unreadable, or
malformed `lanes-config`, malformed `lane-input-paths`, an undeclared lane key, a truncated or
unreadable Git tree, or declared lane/global patterns that match no files in the commit tree
execute fresh without reuse (with `invalid_lanes_config`, `missing_lanes_config`,
`invalid_lane_input_paths`, `missing_lane_inputs`, `missing_git_paths`, or `git_tree_unavailable`
in `decisions`).

CI-esta cannot infer external dependencies, changed services, floating container tags, changed secrets or an incomplete input declaration. Use whole-tree identity unless you can audit the narrower set. Pin external inputs and keep scheduled full runs for state outside Git. An identical Git identity is evidence of identical declared inputs, not proof that the universe is unchanged.

### Guarding lane-input scoping and receipts

`ci-esta adoption`, `ci-esta doctor`, and `ci-esta check-repo` catch three common multi-lane evidence mistakes statically before they silently reduce reuse to 0%:

#### 1. `coarse-lane-inputs` (advisory)

Fires when `resolve-lane-evidence` declares two or more independent lanes with one shared `input-paths` array (and no `lanes-config` or `lane-input-paths`), because editing any file in lane A invalidates lanes B..N.

**Before (cross-lane invalidation):**

```yaml
- id: evidence
  uses: gigaverse-app/ci-esta/actions/resolve-lane-evidence@v1
  with:
    lanes: '{"backend":"Backend","frontend":"Frontend","docker":"Docker"}'
    input-paths: '["backend","frontend","Dockerfile",".github/workflows/ci.yml"]'
```

**After (independent per-lane receipts):**

```yaml
- id: evidence
  uses: gigaverse-app/ci-esta/actions/resolve-lane-evidence@v1
  with:
    lanes: '{"backend":"Backend","frontend":"Frontend","docker":"Docker"}'
    lanes-config: .github/ci-lanes.json
```

Verify the lane config against real history before merging:

```bash
ci-esta replay --root . --history runs.jsonl --lanes-config .github/ci-lanes.json --strict
```

#### 2. `overbroad-global-inputs` (advisory)

Fires when `global_inputs` in `lanes-config` (or inline global `input-paths` in per-lane mode) includes catch-all CI/repo globs (`.github/**`, `.github`, `**`) or pure documentation paths (`README.md`, `CHANGELOG.md`, `docs/**`, `documentation/**`, `*.md`, `**/*.md`). Putting `.github/**` in `global_inputs` makes edits to `observe-ci.yml` or `dependabot.yml` invalidate every build lane; putting `README.md` or `docs/**` there makes docs-only PRs run every OS and Docker lane.

**Before:**

```json
{
  "global_inputs": [".github/**", "README.md", "docs/**"],
  "lanes": {
    "package": { "inputs": ["pyproject.toml", "src/**"] },
    "docker": { "inputs": ["Dockerfile", "src/**"] }
  }
}
```

**After (narrow globals; docs only in lanes that actually read them):**

```json
{
  "global_inputs": [".github/ci-lanes.json", ".github/workflows/ci.yml"],
  "lanes": {
    "package": { "inputs": ["pyproject.toml", "README.md", "src/**"] },
    "docker": { "inputs": ["Dockerfile", "src/**"] }
  }
}
```

Before moving `README.md` or `docs/**` out of `global_inputs`, grep tests, packaging metadata, and linters to confirm which specific lanes read them.

#### 3. `per-lane-receipt-mismatch` (blocking in `check-repo`, high in `doctor`)

In per-lane mode with multiple distinct lanes, `resolve-lane-evidence` populates plural `outputs.receipts` and leaves singular `outputs.receipt` empty (`''`). If the planner still exports `steps.evidence.outputs.receipt` or a lane job still reads `needs.plan.outputs.receipt`, every lane records an empty receipt and reuse is silently 0%.

**Before (silent 0% reuse):**

```yaml
# Planner job outputs:
outputs:
  receipt: ${{ steps.evidence.outputs.receipt || '' }}
# Lane completion step:
- name: ${{ needs.plan.outputs.receipt || 'Uncached validation completed' }}
  run: 'true'
```

**After:**

```yaml
# Planner job outputs:
outputs:
  receipts: ${{ steps.evidence.outputs.receipts || '{}' }}
# Lane completion step (replace `<lane>` with the lane key):
- name: ${{ fromJSON(needs.plan.outputs.receipts || '{}').docker || 'Uncached validation completed' }}
  run: 'true'
```

Run `ci-esta add evidence-reuse --root .` to generate a ready-to-use per-lane snippet with `lanes-config`, plural `receipts`, required read permissions, and a double-quoted `PR evidence #...` ownership marker.

## Reuse policy

| Condition | Result |
| --- | --- |
| Same-repository automatic PR (or first-attempt branch push with `reuse-after-merge: 'true'` and complete `input-paths`), matching receipt, passing first-attempt lane, evidence within `max-age-hours` (default 24h, bounded up to 168h) | Eligible for reuse |
| Another lane failed or the overall workflow was cancelled | This lane can still prove its own completed work |
| Missing receipt, failed/cancelled lane, stale, out-of-bounds `max-age-hours`, or unrelated PR evidence | Execute the lane |
| Newer contradictory failure | Older evidence is revoked according to receipt/head ownership |
| Explicit rerun, manual dispatch, schedule, tag push, fork PR | Execute the lane |
| API unavailable or search limit exceeded | Conservative fallback |

### Bounded freshness (`max-age-hours`)

`resolve-lane-evidence` defaults to `max-age-hours: '24'` so jobs that may depend
on mutable external state, live services, floating container images, or security
advisories stay conservative by default. For deterministic jobs with complete
declared `input-paths` (such as unit, compatibility, and contract test suites),
callers may opt into a longer window up to `168` hours (7 days, matching the
weekly full-validation checkpoint cadence). Values `<= 0`, `> 168`, or non-numeric
strings conservatively disable reuse and execute fresh. Do not raise
`max-age-hours` on security inventory scans, live probes, or jobs with undeclared
external dependencies.

### Per-lane decision explanations (`decisions`)

Every invocation emits a `decisions` JSON output mapping each lane key to its
structured decision and logs one summary line per lane without extra API calls:

- Reused lanes report exact provenance (`source`, `run_id`, `run_attempt`,
  `head_sha`, `completed_at`, `age_hours`, `max_age_hours`, and `pull_request`
  or `branch`).
- Executed lanes report the specific observed `reason_code` and per-source detail
  (such as `expired_candidates`, `receipt_mismatch`, `contradicted_pr_evidence`,
  `contradicted_default_branch`, `revoked_by_older_rerun`, `unverified_pr_ownership`,
  `fork_pull_request`, `non_branch_push`, `rerun_attempt`, `api_limit_exceeded`,
  `permission_denied`, `rate_limited`, `job_inspection_limit`, or `inputs_mismatch_local`). Runs whose
  jobs were not fetched (for example expired candidates) are explicitly marked
  uninspected rather than claiming a receipt or ownership mismatch.

The oldest matching job completion bounds reuse, so a later workflow update
cannot renew an earlier result. If a job lacks its own timestamp the resolver
uses the run timestamp. Invalid or future completion times require fresh work.

`resolve-incremental-pr-base` is a separate lower-level action for scanners that accept a comparison base. It finds a proven successful ancestor of this PR, defaults to a 168-hour freshness window, and returns the supplied PR base when uncertain. It narrows a scan range; it does not justify skipping an entire test suite.

## Lists that decide whether a check runs

A hand-written path list has the same weakness as narrowed inputs: nothing keeps it
complete. A file it forgets does not cost time, it skips the check.

`ci-esta adoption` reports `path-list-gap` when a job's `if` reads a `dorny/paths-filter`
output and the job runs a script, a local action or a local workflow that the list does not
match. It names the files. For each one, check whether another job covers a change to it. If
none does, add it to the list. If one does, record that in `.github/ci-esta-reviewed.yaml`.

No finding does not mean the list is complete. The check reads workflows, not programs, so
look yourself for:

- the workflow file that holds the job;
- tool configuration, lock files and pinned versions the job reads;
- files a script opens by path;
- filters inside a local composite action, conditions that read the filter's combined `changes`
  output, and lists in `on: paths:`, none of which it inspects.

It also reports `reuse-no-lanes` when `resolve-lane-evidence` is called with `lanes: '{}'`,
which can never let a job rest.

## Strict required checks

Use `validation-gate` with the aggregate job's direct `needs` and a boolean `required` map containing exactly those job keys. A job must succeed, or be explicitly unneeded and skipped. Failed, cancelled, missing and unexpectedly skipped jobs fail the gate. Keep the planner itself required so a broken admission decision cannot turn the aggregate green.

A gate in selected-lane mode (`lanes` plus `lane-jobs`) is what `ci-esta check-workflow`
verifies, and the check refuses a `required` map. To reuse there, let the evidence step
admit the lanes: give it the planner's lanes and, per lane, the evidence keys of every job
that lane gates. Its `admitted-lanes` output reports a lane as `false` only when all of
them are proven, so publish it as the planner's `lanes` output. Job conditions, `lane-jobs`
and the gate stay unchanged, and a partly proven lane runs in full:

```yaml
- id: evidence
  uses: gigaverse-app/ci-esta/actions/resolve-lane-evidence@v1
  with:
    lanes: ${{ env.TEST_LANE_JOBS }}   # {"py311":"Tests (3.11)","py314":"Tests (3.14)"}
    planned-lanes: ${{ steps.plan.outputs.lanes }}
    lane-keys: '{"tests":["py311","py314"]}'
    # receipt inputs as above
# job outputs: lanes: ${{ steps.evidence.outputs.admitted-lanes }}
```

`ci-esta check-workflow` verifies that each lane's keys name every job the lane gates,
expanding static matrices into GitHub's job names. Without that check, a newly added
matrix cell missing from the list would be skipped as proven, and its failure would pass
the gate on the next push that changes nothing the receipt binds. `lanes` and `lane-keys`
must be literal JSON or `${{ env.NAME }}`, and a gated job needs a static matrix of lists
(no `include`, `exclude` or expressions), so the check can read them. A second evidence
step for another lane can take the first step's `admitted-lanes` as its `planned-lanes`.

[pytest-quint-connect](https://github.com/gigaverse-app/pytest-quint-connect/blob/main/.github/workflows/ci.yml) and [pytest-selective](https://github.com/gigaverse-app/pytest-selective/blob/main/.github/workflows/ci.yml) use this.

## Permissions

Evidence discovery uses `contents: read`, `actions: read`, and `checks: read`. Complete PR file collection also needs `pull-requests: read`. Do not run untrusted PR code with elevated credentials. These examples use the ordinary `pull_request` event, not `pull_request_target`.

If another workflow calls this one with `workflow_call` (a release workflow that reruns CI on the tag, for
example), the calling job must grant the same permissions. GitHub refuses to start a called workflow whose jobs
request more than the caller grants, so the release fails at startup, with no job logs, the first time it runs
after evidence reuse is adopted. pytest-quint-connect's v1.2.0 Publish failed this way.

## Reuse after a merge

Set `reuse-after-merge: 'true'` and declare complete `input-paths` for jobs whose
execution contract is the same on PRs and branch pushes. A first-attempt push
resolves exactly one merged, same-repository PR whose merge commit matches the
push and whose base branch matches the destination. It then uses the existing
workflow/job/receipt resolver; the merge event itself is never proof. Changed
inputs, stale or missing completion receipts, newer contradictory runs, API
uncertainty and explicit reruns execute fresh validation. No extra permissions
beyond the existing read-only evidence permissions are needed.

**Add the ownership marker; reuse after a merge depends on it.** GitHub often
leaves a run's `pull_requests` empty, even for an ordinary same-repository PR.
The push after the merge then rejects every PR run as "not associated with PR #N"
and executes every lane, with no other symptom. Add this top-level step to the
planning job; nested composite steps are not exposed by the jobs API:

```yaml
- name: "PR evidence #${{ github.event.pull_request.number }} head ${{ github.event.pull_request.head.sha }}"
  if: github.event_name == 'pull_request'
  run: 'true'
```

This marker proves association only; the executed lane still needs its own
successful completion receipt. `ci-esta adoption` reports `reuse-ownership-marker`
when reuse after a merge is enabled without it, and `reuse-receipt` when no step
records the receipt.

The receipt binds the tested merge's inputs. A PR that was behind its base when
it merged, because another PR changed a declared input in between, correctly
executes fresh on the push.

## Proof from the default branch

A pull request's runs prove a lane only for that pull request. The default
branch's own push runs execute its merged, trusted workflow, so CI-esta also
accepts a successful first-attempt push run within `max-age-hours` (default 24h,
bounded up to 168h) whose job carries the identical receipt: the same inputs,
execution context and format. The newest such run decides, so a newer failure of
that job for those inputs revokes older proof. Fork PRs, tag pushes, reruns,
schedules, and manual dispatches never consume default-branch proof. This covers
a release whose base pull request changed only documentation and so never ran
the lane, while an earlier push proved the same inputs.

## Root Python release versions

`reuse-version-only-release: 'true'` additionally recognizes a strict Release
Please transition in a root Python project. It requires Python 3.11+, full Git
history, a clean tracked checkout and complete `input-paths`. The only permitted
changes are an increasing stable project version in `pyproject.toml`, the matching
editable root package in `uv.lock`, the matching `.` release manifest entry, and
`CHANGELOG.md`. Every other byte of the Python manifests, including dependency
versions and comments, remains significant. Unknown or inconsistent edits retain
full validation.

This mode binds runtime proof to the validated base's exact inputs. It still
requires a fresh matching completion receipt, from the PR merged at that base or
from a default-branch push run (below); merely recognizing a version bump cannot
skip anything. A previous unsuccessful run of
the release head prevents reaching back to that base proof.

The `release-only` output describes the recognized release transition, not a
successful reuse decision. Consumers must gate skips on the individual `reused`
booleans and keep package build, version metadata, wheel and source-distribution
installation checks mandatory. CI-esta's publishing workflow retains full
exact-tag validation. Publishing, schedules and manual full checkpoints do not
consume this evidence.

**Refresh the release PR after main's CI, not on push.** The proof is the merged
base's completion receipt, which exists only once `main`'s CI has finished on that
commit. If Release Please runs on `push`, the release PR's CI starts while `main`'s
CI on the same code is still running, finds no receipt, and executes every lane.
Trigger Release Please with `workflow_run` after a successful push CI on `main`.
`ci-esta adoption` reports `release-refresh-timing` when version-only reuse is
enabled and Release Please runs on push.

## Early Release Please scope classification

`gigaverse-app/ci-esta/actions/release-scope@v1` classifies a Release Please
pull request right after `actions/checkout` inside the existing planner job,
before installing runtimes, restoring selector caches, or planning test shards.
It runs with `actions/github-script` and the runner's standard-library Python
3.11+, adds no runner job, and always fails closed to `release-only: 'false'`
when anything is uncertain.

```yaml
# Requires contents: read and pull-requests: read.
- uses: actions/checkout@v7
  with:
    fetch-depth: 2 # or 0 when the planner also needs full history
- uses: gigaverse-app/ci-esta/actions/release-scope@v1
  id: release
  with:
    profile: python # see Profiles below
    branch: release-please--branches--main
    # Optional newline-separated overrides (trimmed, case-insensitive).
    # test:* is always enforced even when these are omitted.
    override-labels: |
      run-coverage
    override-label-prefixes: |
      risk:
```

### Inputs and outputs

- **`profile`** (required): `python`, `python-module`, `python-workspace`, `simple` or `services`.
- **`branch`** (required): exact expected Release Please PR head ref.
- **`override-labels`** (optional, default `''`): newline-separated exact PR
  label names that force normal CI (`release-only: 'false'`). Blank lines are
  ignored; entries are trimmed and matched case-insensitively.
- **`override-label-prefixes`** (optional, default `''`): newline-separated PR
  label prefixes that force normal CI (`release-only: 'false'`). Blank lines are
  ignored; entries are trimmed and matched case-insensitively. `test:` is always
  enforced and cannot be disabled.
- **`outputs.release-only`**: `'true'` only when every verification check passes;
  otherwise `'false'`.
- **`outputs.version`**: the verified canonical SemVer (`X.Y.Z`) reported by the
  shared classifier when a single version is verified and `release-only` is `'true'`;
  empty string (`''`) when `release-only` is `'false'` or `profile` is
  `'services'`.

### Profiles

- **`python`** reuses `actions/resolve-lane-evidence/release_version.py` directly.
  The diff between the merge base and merge head must modify only regular
  (`100644`) UTF-8 files from `pyproject.toml`, `uv.lock`,
  `.release-please-manifest.json`, and optional `CHANGELOG.md`, with a strict
  canonical SemVer (`X.Y.Z`) increase matching `[project].version`, the unique
  editable/virtual root package in `uv.lock`, and `"."` in the manifest. Every
  other byte of `pyproject.toml` and `uv.lock` (including dependencies, comments,
  and formatting) must remain identical.
- **`python-module`** requires the same changes as `python` plus a matching
  top-level `__version__` string literal update in `src/<package>/__init__.py`.
  The package directory uses the normalized project name with underscores.
  Any other source edit forces normal CI.
- **`python-workspace`** requires a synchronized canonical SemVer (`X.Y.Z`)
  increase across root `pyproject.toml`, every explicit unique canonical
  relative member declared in unchanged `[tool.uv.workspace].members`
  (`<member>/pyproject.toml`, no globs, path traversal, exclusions, or nested
  workspaces), the matching unique editable/virtual `[[package]]` entries for
  root and every member in `uv.lock` (plus `[manifest].members` when present),
  the sole `.` entry in `.release-please-manifest.json`, and optional modified
  regular UTF-8 `CHANGELOG.md`. Every other byte of root/member
  `pyproject.toml` files and `uv.lock`, and any other file or ambiguity, forces
  normal CI.
- **`simple`** requires a stable version increase in the sole root manifest
  entry (`.`). Only the optional creation or update of a regular UTF-8
  `CHANGELOG.md` may accompany it.
- **`services`** validates a root `.release-please-manifest.json` whose keys are
  exclusively `.releases/<service>` entries with an unchanged service set (no
  services added or removed) and non-decreasing canonical SemVer values with at
  least one strict increase. Every bumped service must modify its existing
  regular `100644` `.releases/<service>/version.txt` to the exact matching
  version string (optional trailing newline only) and may modify (`M`) or create
  (`A`, for an already-registered service's first release) a regular `100644`
  UTF-8 `.releases/<service>/CHANGELOG.md`. Any edit to `release-please-config.json`,
  unbumped services, other files, file modes, symlinks, or binary blobs returns
  `'false'`.

### Verification and trust boundary

`release-scope` returns `release-only: 'true'` only when all of the following hold:

- First execution of a `pull_request` workflow. By default only attempt 1 qualifies.
  For release PRs opened by `github-actions[bot]`, set `allow-approved-first-run: 'true'`
  and grant the classifier job `actions: read` to support GitHub approval before
  execution. Attempt 2 then makes up to two additional reads to verify attempt 1
  of that run was blocked (`action_required`) on the same bot PR and head with
  zero jobs. Any missing proof, actual rerun or later attempt runs normal CI.
  All the checks below still apply.
- Same-repository open PR (`head.repo` and `base.repo` match the repository)
  targeting the live default branch from the exact configured `branch` head ref.
- No `test:*` override label (such as `test:full`, `test:affected-deep`, or
  `test:deep`) and no label matching configured `override-labels` or
  `override-label-prefixes` on the triggering PR payload, the event `label`
  object, or the live pull request returned by `pulls.get` (catching labels
  added after trigger with no extra API calls).
- Exact live SHA agreement across `pulls.get`, `repos.getBranch`,
  and local Git: `HEAD` equals the live `merge_commit_sha`, its exact parents
  are `[base.sha, head.sha]`, `base.sha` matches the live default-branch tip,
  and tracked working-tree status is clean. Shallow `fetch-depth: 1` checkouts,
  direct head checkouts, dirty tracked files (such as a tracked `.test-impact/`
  cache), stale runs, conflicts, and GitHub API errors all return `'false'` and
  an empty `version`.

**Trust boundary for callers.** `release-only: 'true'` proves only that the PR
merge tree is a fresh, strictly bounded release-metadata transition on the
expected Release Please branch. It does **not** prove base-branch CI freshness,
issue or verify completion receipts, or replace packaging, distribution, or
publication checks. Callers remain responsible for base-branch evidence or
freshness policies, mandatory package/release checks, and gating on any
non-label workflow override inputs.

### Guarding caller workflows

Two common wiring mistakes silently break early release classification or normal
pull-request execution:

1. **Missing `release-scope` prerequisites:** omitting `pull-requests: read` or
   `contents: read` (including via a job-level `permissions:` override), leaving
   `actions/checkout` at its default `fetch-depth: 1`, or checking out the PR
   head ref directly causes `actions/release-scope` to fail closed to
   `release-only: 'false'` on every run.
2. **Implicit `success()` behind a skipped classifier:** placing a conditional
   classifier job ahead of a skip-tolerant planner (`!cancelled()`) breaks any
   downstream job whose `if:` omits a status check function (`!cancelled()`,
   `always()`, `failure()`, `success()`), because GitHub Actions implicitly
   prepends `success()` across **all transitive ancestors** and skips the job
   whenever the classifier was skipped on ordinary PRs.

Pin both invariants across `.github/workflows` in your CI policy tests using
`assert_release_scope_wiring` and
`assert_no_implicit_success_on_skipped_ancestors` from
`ci_esta.testing.workflow_policy` (also checked automatically by
`ci-esta check-workflow`).

To waive skipped planners or test jobs at the aggregate gate without duplicating
shell checks, wire `release-job`, `release-only`, and `release-waive` directly
into [`actions/validation-gate`](selected-gates.md#release-only-waiver) and read
its `release-only` output in any downstream status publisher.

## Publishing reusable pytest gate status

`gigaverse-app/ci-esta/actions/publish-pytest-evidence@v1` owns the producer
side of the commit-status contract consumed by
`resolve-pytest-evidence` (`success-status-context`). Run it at the end of a
merge-gate job with `if: ${{ always() }}` and `statuses: write` permission. Give the validation-gate step the ID `gate`. A release waiver must skip both planning and tests.

```yaml
- name: Publish pytest evidence status
  if: ${{ always() }}
  continue-on-error: true
  uses: gigaverse-app/ci-esta/actions/publish-pytest-evidence@v1
  with:
    plan-result: ${{ needs.plan.result }}
    test-result: ${{ needs.test.result }}
    gate-status: ${{ job.status }}
    shard-count: ${{ needs.plan.outputs.shard-count }}
    release-only: ${{ steps.gate.outputs.release-only }}
    context: ci-observability/python-tests
```

### Shared producer and consumer contract

- **Trusted commit identity only:** `publish-pytest-evidence` accepts no `sha`,
  `base-sha`, or `target-url` inputs. It derives the target commit SHA
  (`pull_request.head.sha` on `pull_request`, `context.sha` otherwise), PR base
  SHA (`pull_request.base.sha`), repository, and run URL exclusively from
  GitHub's `context`.
- **Reusable status (`reusable: 'true'`):** Emits
  `Default gate passed; base=<40-hex-base-sha>` only on first-attempt,
  same-repository `pull_request` runs where `gate-status == 'success'`,
  `plan-result == 'success'`, and either `test-result == 'success'` or
  (`shard-count == '0'` and `test-result == 'skipped'`).
  `resolve-incremental-pr-base` parses this status through the same module and
  requires matching context, `state: 'success'`, exact first-attempt run URL,
  and the current PR base SHA.
- **Truthful non-reusable skips (`reusable: 'false'`):** Verified release-only
  skips (`release-only: 'true'`, `plan-result: 'skipped'`,
  `test-result: 'skipped'`, `gate-status: 'success'`) publish `state: 'success'`
  with `Release-only metadata change; Python tests skipped`, so branch
  protection passes while later commits on the release branch never treat
  skipped validation as tested pytest proof. Reruns (`GITHUB_RUN_ATTEMPT != 1`),
  fork PRs, and non-PR events also publish non-reusable descriptions.
- **Fail closed and retry transient errors:** Any failed, cancelled, empty, or
  unknown `gate-status`, `plan-result`, or `test-result` (or missing PR base
  SHA) publishes `state: 'failure'` and `reusable: 'false'`. Transient GitHub
  API errors (403 rate limits, 429, 5xx, network errors) retry up to 3 attempts
  with linear backoff; permanent 400/401/404/422 errors fail immediately.

## Early release-base validation proof

`gigaverse-app/ci-esta/actions/verify-release-base@v1` pairs with `release-scope`
when a workflow skips heavy setup and per-lane receipt planning on strict
release-only pull requests. It reuses `resolve-incremental-pr-base/search.cjs`
(`EvidenceSearch`), `resolve-lane-evidence/merged.cjs` (`mergedPullRequest`), and
`resolve-lane-evidence/decisions.cjs` (`parseMaxAgeHours`) to prove that the exact
tested merge base (`HEAD^1`) already passed the same workflow's `plan-job` and
`gate-job` without fabricating completion receipts.

```yaml
# Requires actions: read, contents: read, and pull-requests: read.
- uses: actions/checkout@v7
  with:
    fetch-depth: 3 # inspect merge, both parents, and base^1
- uses: gigaverse-app/ci-esta/actions/verify-release-base@v1
  id: base-proof
  with:
    gate-job: Validation gate
    plan-job: Plan validation
    release-branch: release-please--branches--main
```

`proven` is `'true'` (with numeric `proof-run-id` and single-line `reason`) only
when all of the following hold:

- First-attempt, same-repository `pull_request` merge checkout whose local `HEAD`
  equals the tested merge SHA with exact parents `[base.sha, head.sha]` and no
  prior contradicting run of this workflow on the current release PR head.
- **Direct default-branch proof:** the latest conclusive run of this workflow on
  `HEAD^1` (on the default branch via `push`, `schedule`, or `workflow_dispatch`)
  is a fresh (`<= max-age-hours`, default `168`), first-attempt success whose
  unique `plan-job` and `gate-job` succeeded. A failing or rerun latest
  default-branch run is a hard stop and never falls through to an older PR.
- **Unique merged source PR proof:** when no direct run proves `HEAD^1`,
  `mergedPullRequest` resolves exactly one same-repository PR merged at `HEAD^1`
  targeting the default branch (excluding chained release PRs), its `base.sha`
  equals `HEAD^1^1`, its checked head commit's Git tree equals `HEAD^1^{tree}`,
  and its latest conclusive same-workflow `pull_request` run is a fresh,
  first-attempt success created at or after `HEAD^1^1`'s commit time whose unique
  `gate-job` and `plan-job` succeeded — with `plan-job` carrying the successful
  `PR evidence #<N> head <sha>` ownership marker step.

Every ambiguity, stale base, tree divergence, missing ownership marker, fork,
rerun, expired run, or GitHub API error fails closed (`proven: 'false'`, empty
`proof-run-id`) so callers execute normal validation. Callers still own version
and lockfile consistency checks, required gate enforcement, and publication checks.

### Revalidate stale squashes

Set `recheck-parent: 'true'` to recover a comparison base when source PRs passed
against an older branch tip. This adds no searches on an ordinary exact match.
The release head must directly follow the current base and have the merge tree.
The action then checks first parents one at a time, using the same direct or
merged-PR rules, and returns the nearest proven one. It only steps past a squash
whose own PR has a fresh successful first attempt with ownership evidence. A
failed, rerun, unowned or missing run, a different landed tree, or an API error
ends the search with an empty output.

A merged release PR is also stepped over, never used as proof: its own run may
have waived every test lane. It must pass the same checks, except that its
`plan-job` may be skipped while its `gate-job` passed. The version, lock and
changelog edits it landed stay in the range you recheck, so your selector must
recognize version-only edits to avoid selecting everything.

The search covers at most five commits and only the history you fetch. Going back
`N` commits needs checkout depth `N + 3`: depth 4 checks the immediate parent,
depth 8 or full history covers all five.

Even on success, `proven` remains `'false'` and `proof-run-id` stays empty.
`recheck-base` is the earlier validated SHA, **never a skip signal**. Plan the
whole change from that SHA, including the unverified squash, and require the
selected checks to pass on the current code. Only omit release metadata already
verified independently. On empty output or a range the caller cannot validate,
retain normal fallback checks.
