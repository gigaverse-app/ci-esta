---
name: ci-esta
description: Adopt CI-esta in GitHub Actions with affected-test selection enabled by default. For full adoption, implement and verify all applicable capabilities, including reuse, caching, learned scheduling, reports, telemetry and full checkpoints. Measure completed runs, preserve the complete test inventory, prove selection with same-head controls, and open a pull request. Works for any application language. Also use it to investigate CI efficiency across many runs, such as slow jobs and steps, queueing, cancelled or superseded work, repeated failures and cost.
license: Apache-2.0
---

# Set up CI-esta in a repository

You are a coding agent improving the GitHub Actions CI of the repository you are working in. This file is the whole
procedure. Follow it in order and open a pull request; fix missing shared capabilities upstream instead of copying a runner into the consumer. Step 4 links recipes: read those needed for the requested scope,
because they hold the workflow YAML. Other links are for depth only. Links into the CI-esta site point at
each page's Markdown (`.md`); the same address ending in `/` instead of `.md` is the HTML page.

CI-esta reads completed runs as data and reports the time to the required check, summed runner time, per-job and
per-step timings and the dependency critical path. Its public actions then shorten CI without weakening it. The
human keeps merging, required-check settings, runner groups and secrets.

**Ground rules**

- Work on a new branch and open a draft pull request. The repository's AGENTS.md, CONTRIBUTING, pull request
  template and AI or attribution policy win over this file on style, commit format and attribution.
- Never print, log or commit a token. Credentials go in environment variables, never in arguments.
- Never change repository settings, rulesets, required checks, runner groups or secrets. Stop and tell the human,
  with the exact step, when the next move needs one.
- Test selection is integral and enabled by default for adoption: use Bun native affected selection,
  Cargo/nextest affected selection, or pytest-selective as appropriate. Preserve inventory, contracts,
  isolation and full checkpoints. Optional means a consumer can explicitly opt out; it does not authorize
  an agent to omit selection.
- When a job narrows files after `plan-work`, pass its `selection-base` output to the file selector.
  Forward an empty value as a full run. On a PR merge built after the target branch advances,
  verify that unrelated target-branch changes drop out and that a lockfile changed by the PR still runs the suite.
  See [whole-lane planning](https://ci-esta.readthedocs.io/en/latest/docs/bun-test-selection.md#whole-lane-planning).
- Express non-import inputs with pytest-selective's reader-owned sidecars or directory manifests,
  including for Bun and other non-Python adapters. Reuse the lightweight
  `selective-deps` API rather than a parallel parser or reader-hash registry.
  Follow [the authoring rules](https://ci-esta.readthedocs.io/en/latest/docs/dependency-declarations.md):
  one `.gv-dependencies.yaml` per directory, not a sidecar per file; `kind: import` for scripts a reader
  executes; `kind: content` for fixtures, snapshots and embedded files; `{stem}` for sibling pairs;
  `inputs: []` with a mandatory `reason` (and no `kind:`) for reviewed runtime readers without repository
  inputs; `reason` instead of copied comments. For Bun, run `ci-esta bun-declarations` with
  the lanes' roots first: it lists every undeclared reader, declarations no test reaches and directories
  to merge in one run. For Cargo, run `ci-esta cargo-declarations` (requiring `cargo-selective`) to list
  every reachable undeclared reader with `file:line:reason`, unreached `.rs` declarations and crowded
  sidecar directories, or `ci-esta cargo-declarations --scaffold` to print conservative
  `inputs: ["//**"]` `.gv-dependencies.yaml` templates with `# file:line: detail` comments before
  narrowing each reader. Run the audit again before opening the PR and act on every line it prints.
  Add `ci-esta bun-declarations --strict --root …` or `ci-esta cargo-declarations --strict` to a CI job
  with the corresponding toolchain installed so the result stays clean.
- When jobs exchange evidence, forward each producer's uploaded artifact identity through job and
  reusable-workflow outputs. Test a partial rerun on the adoption PR. The gate must accept retained
  successful siblings and fail on missing required proof. Attribute retained work to its producing
  attempt. Follow the [partial rerun recipe](https://ci-esta.readthedocs.io/en/latest/docs/selected-gates.md#partial-reruns-and-lane-artifacts).
- **Re-run what failed first** whenever selection runs: `resolve-previous-failures` (Bun, pytest, or
  `test-files: nextest` JUnit) feeds `run-bun-tests` / `run-cargo-tests` `previous-failures`, or the pytest
  changed-files list plus `ci-esta-pytest canary-run`. Always pass `output: ${{ runner.temp }}/previous-failures.txt`
  to `actions/resolve-previous-failures` so the generated file stays outside the checkout and never trips
  `require_committed_tree`. Previous failures are re-selected even when untouched, and a still-red PR stops
  after that batch. Upload each run's JUnit so the next run can read it. See
  [failed-first](https://ci-esta.readthedocs.io/en/latest/docs/failed-first/).
- For long, independently repeatable Playwright cases, consider [test-recovery](https://ci-esta.readthedocs.io/en/latest/docs/test-recovery/)
  across CI attempts on the same commit and immutable deployment. Verify that only the failed case runs
  again and that a changed target rejects reuse. Start fresh if the plan or fixtures changed. Use
  Playwright retries for flakes within a single job.
- A request for **full adoption** includes every applicable capability: selection, lane planning, validated
  evidence reuse, measured setup/cache, learned timing and scheduling, strict gates, PR reports, telemetry
  and full checkpoints. Track each through implementation and verification. Do not silently defer them.
  A missing destination or access is a concrete blocker to resolve, not an opt-out. Explain genuinely
  inapplicable features (for example a floating compatibility probe cannot reuse a locked-environment receipt).
- For a narrowly scoped optimization, choose one measured improvement. That limit never narrows an
  explicit full-adoption request. Keep every existing test, required check, coverage threshold and full run.
- **Lane scoping & soundness protocol** whenever configuring `resolve-lane-evidence@v1`:
  - For workflows with **2 or more independent lanes**, always use per-lane `lanes-config` (e.g.
    `.github/ci-lanes.json`) and plural `receipts` (`fromJSON(needs.plan.outputs.receipts || '{}').<lane>`)
    rather than one shared global `input-paths` array (otherwise editing a file in lane A invalidates
    lanes B..N and makes cross-lane reuse impossible).
  - Keep `global_inputs` narrow: list only files that genuinely affect every lane (for example
    `.github/ci-lanes.json`, `.github/workflows/ci.yml`, `.github/actions/<shared>/**`, root lockfiles).
    Never put `.github/**` or pure documentation (`README.md`, `docs/**`, `documentation/**`,
    `CHANGELOG.md`, `*.md`) in `global_inputs`.
  - **Empirically verify before excluding any file:** before removing `README.md`, `docs/**`, or a
    `.github/` file from `global_inputs` or a lane, grep tests, build scripts, packaging configs
    (`pyproject.toml`, `Cargo.toml`, `package.json`), and linters to prove which lanes actually read
    it. Add `README.md` or docs ONLY to the specific packaging or doc-test lane(s) that read them.
  - **Counterfactual replay before merging:** run
    `ci-esta replay --root . --history runs.jsonl --lanes-config .github/ci-lanes.json --strict`
    against real run history before merging lane configs to verify **0 hidden historical failures**
    and measure the projected reuse rate.
- **Hard-won anti-patterns to avoid from day one:**

  | Trap | Symptom | Error-proof fix |
  | --- | --- | --- |
  | Missing `checks: read`, `actions: read`, or `pull-requests: read` with `resolve-lane-evidence` / `reuse-after-merge: 'true'` | 403 `permission_denied` -> silent `0/N` reuse (job-level `permissions:` replaces workflow-level) | Grant `actions: read`, `checks: read`, `contents: read`, and `pull-requests: read` on the planner job |
  | Unquoted `name: PR evidence #${{ ... }}` | YAML parses `#` as a comment and truncates the ownership marker -> post-merge reuse rejects every PR run | Always double-quote `name: "PR evidence #${{ github.event.pull_request.number }} head ${{ github.event.pull_request.head.sha }}"` |
  | Single global `input-paths` on >= 2 lanes, or `.github/**` / `README.md` / `docs/**` in `global_inputs` | Editing lane A invalidates lanes B..N (`0/N rested`), or docs-only PRs run OS/Docker builds | Use per-lane `lanes-config` + `receipts` with narrow `global_inputs`; put `README.md`/docs only in lanes that read them |
  | Switching to `lanes-config` while leaving singular `outputs.receipt` | Per-lane mode leaves singular `outputs.receipt` empty -> silent `0%` reuse | Export `receipts: ${{ steps.evidence.outputs.receipts || '{}' }}` and read `fromJSON(needs.plan.outputs.receipts || '{}').<lane>` |
  | `reuse-after-merge: 'true'` + default-branch-only `cache-to` or `actions/cache/save` | Post-merge skips starve caches to 0% hits (cache starvation catch-22) | Warm base layers conditionally on PR misses via `gigaverse-app/ci-esta/actions/docker-stage-key@v1`, use `promote-merged-pr-timings@v1`, or add a scheduled warmer |
  | `docker buildx --cache-from type=gha` inside a shell `run:` step without runtime env | Missing `ACTIONS_CACHE_URL` / `ACTIONS_RUNTIME_TOKEN` -> silent 0% cache hit | Add `crazy-max/ghaction-github-runtime@v3` earlier in the job, or use `docker/build-push-action` |
  | Docker `services:` Postgres container startup on every job | 20-35s/job initialization overhead | Replace with `gigaverse-app/ci-esta/actions/setup-native-postgres@v1` (2-5s) where applicable, or gate the job with `resolve-lane-evidence` / `plan-work` |
  | `workflow_run` observer cancelling in-progress reports or relying only on `pull_requests[0]` | PR stickies freeze or older updates overwrite newer ones when `workflow_run.pull_requests` is empty | Scaffold with `ci-esta init observer`: shared `concurrency` group keyed on `head_branch \|\| id` with `cancel-in-progress: false` and `format('{0}', github.event.workflow_run.pull_requests[0].number \|\| '')` (`ci-observability@v1` auto-resolves empty `pull_requests[]`) |
  | Misreading `0 reused` on Push #1 of a PR sticky | Confusing skipped lanes with broken reuse | Distinguish **Lane Selection (skipped)** (unaffected by diff) vs **Lane Reuse (rested)** (identical inputs matched a prior passing receipt on Push #2+, rebases, cross-lane edits) vs **post-merge `main` reuse** (`reuse-after-merge: 'true'`) |

- Offer `ci-esta init weekly-checkpoint` (or `ci-esta checkpoint init`) for a weekly full checkpoint. It generates a small adopter-owned schedule
  using `gigaverse-app/ci-esta/actions/weekly-checkpoint@v1`; configure the target workflows, ref and inputs
  as needed. Verify each target runs full validation on `workflow_dispatch` and bypasses receipt reuse.
  See [weekly checkpoints](https://github.com/gigaverse-app/ci-esta/blob/main/docs/weekly-checkpoints.md).
- If a command fails, report the command and its error. Never work around a failure with `|| true`, a hand-written
  completion receipt, a widened gate or a deleted test.
- If a job already fails on the default branch, link a failing run of the unchanged workflow as proof: a
  default-branch run, or, when the default branch has no runs (a new fork), the first run of the throwaway baseline
  pull request in step 3. Then either fix it in a separate commit that the pull request names and that the
  BEFORE/AFTER comparison leaves out, or leave it failing and report it. Never fold such a fix silently into the
  measured change.
- **Waiting for runs.** For a pull request, use `gh pr checks NUMBER --repo "$REPO" --watch --interval 30`: it reads
  every check through GraphQL, whose allowance is separate from REST. For any other run, poll it with one request
  every 30 seconds:
  `until [ "$(gh api "repos/$REPO/actions/runs/RUN_ID" --jq .status)" = completed ]; do sleep 30; done`, then read
  `.conclusion` the same way. `gh run watch` spends several REST requests on every refresh, from the 5,000 an hour
  shared by every session signed in as the same user. If `gh` reports a rate limit, read `x-ratelimit-remaining` and `x-ratelimit-reset` from a real response, `gh api -i user`,
  and wait until then instead of retrying. Do not trust `gh api rate_limit`: it can show a different counter from the
  one that refuses calls. GraphQL has its own headers: `gh api graphql -i -f query='{viewer{login}}'`. Its answers can
  alternate between two counters; go by the lower.

## Investigate CI efficiency across many runs

For "why is CI slow or expensive", start here rather than with one run. `ci-esta runs` reads whole weeks: 100 runs
per request, finished runs cached, so ask about the full period and all workflows instead of a small sample.

```bash
export GH_TOKEN="$(gh auth token)"
ci-esta runs --repository "$REPO" --since 30d --runners > history.jsonl    # at least 1 REST request per run
ci-esta waste history.jsonl --root .    # the checkout of $REPO; reads only, never fetches
```

`ci-esta waste` ranks the runner time that a fix would have avoided: runs a newer push replaced, work repeated for a
push and a pull request or after a merge, and documentation-only changes. Each minute counts once.

- Read *Not checked* first and follow its command: until then, part of the waste is unknown, not absent.
- Open the example runs before you propose a fix. A saving is the most the fix can give.
- *Worth a look* is not waste. Ask before you change any of it.

[How each cause is decided](https://ci-esta.readthedocs.io/en/latest/docs/run-waste.md). The queries below are for
deeper questions, such as which jobs and steps are slow, what fails repeatedly and how long jobs wait for a runner.

```bash
ci-esta runs --repository "$REPO" --since 7d > runs.jsonl    # one line per run: {repository, run, jobs}
cat > ci.jq <<'EOF'
def secs(a; b): (b | fromdate) - (a | fromdate);
def pct(p): sort | .[((length - 1) * p) | round];
def work: .run.path as $path | .jobs | unique_by([.name, .started_at, .completed_at])[]
  | select(.conclusion != "skipped" and .steps != [] and .started_at and .completed_at) | . + {path: $path};
def rank: group_by(.k) | map({k: .[0].k, n: length, s: map(.s)}) | sort_by(-(.s | add))[:20][]
  | [(.s | add), .n, (.s | pct(.5)), (.s | pct(.9)), .k] | @tsv;
EOF
ask() { jq -rs -L . "include \"ci\"; [$1] | rank" "${2:-runs.jsonl}"; }
```

Each question prints total seconds, count, median, p90 and name, largest total first. The two about steps need
`--steps`, which reads about 10 jobs per second: add it with `--workflow FILE` for the workflows that matter, or leave
it running over the whole period.

```bash
# Which jobs use the most runner time?
ask '.[] | work | {k: "\(.path) \(.name)", s: secs(.started_at; .completed_at)}'
# Which steps? (--steps)
ask '.[] | work | .name as $job | .steps[] | select(.started_at and .completed_at)
  | {k: "\($job) / \(.name)", s: secs(.started_at; .completed_at)}'
# How long does a workflow take from start to finish?
ask '.[].run | select(.run_attempt == 1 and .conclusion == "success") | {k: .path, s: secs(.run_started_at; .updated_at)}'
# How much runner time went to cancelled and failed runs?
ask '.[] | .run.conclusion as $end | select($end == "cancelled" or $end == "failure") | work
  | {k: "\($end) \(.path)", s: secs(.started_at; .completed_at)}'
# Which pull request runs kept going after a newer push, and for how long?
ask 'map(.run | select(.event == "pull_request")) | group_by([.path, .head_branch])[] | sort_by(.created_at) | . as $r
  | range(length - 1) | select($r[. + 1].created_at < $r[.].updated_at)
  | {k: $r[.].path, s: secs($r[. + 1].created_at; $r[.].updated_at)}'
# Which steps fail repeatedly? The count is the number of failures. (--steps)
ask '.[] | work | select(.conclusion == "failure") | .name as $job | .steps[] | select(.conclusion == "failure")
  | {k: "\($job) / \(.name)", s: 1}'
```

Which jobs decide the wait: take a run near the median and run `ci-esta report --critical-path` as in
[step 3](#3-measure).

What the fields mean:

- `run.created_at` is when the run was triggered; `run.run_started_at` is when its latest attempt began. A job's
  `created_at` is when it was queued, after the jobs it needs, so `started_at - created_at` is the wait for a runner.
- Group workflows by `run.path`. `run.name` changes from run to run when a workflow sets `run-name`.
- An absent field was not read; `null` means GitHub has no value. After "re-run failed jobs", the new attempt repeats
  the jobs it kept, with the same times: `work` counts each once.
- A job with `steps: []` never ran: it was skipped, cancelled while queued, or is a check that an action added, such as
  a test report. `work` leaves it out.
- Summed job time is runner time. It is not how long anyone waited, and shortening a job off the critical path saves
  money, not time.

Runner names and labels, a job's queue time and its attempt number exist only in REST, at one request per run.
Choose the runs that matter, by filter or by ID, and use `--runners`, which includes the steps. It states the cost
first, and reads about 10 runs per second, so it is also the faster way to steps for a few hundred runs:

```bash
jq -r '.run | select(.path == ".github/workflows/ci.yml" and .conclusion == "success") | .id' runs.jsonl | head -100 \
  | ci-esta runs --repository "$REPO" --run-ids - --runners > runners.jsonl
# How long do jobs wait for a runner, by runner label?
ask '.[] | work | {k: (.labels | join(",")), s: secs(.created_at; .started_at)}' runners.jsonl
```

If GitHub pauses the command it continues by itself, and after an exhausted allowance the same command resumes from
its cache. [All options and costs](https://ci-esta.readthedocs.io/en/latest/docs/ci-optimization.md#investigate-many-runs).

Report each finding with its total, sample count and period, name runs that show it, and rank by what a fix could
save. Then change one thing through the steps below and compare the same question before and after.

## 1. Preflight

Run these and note the answers. Every later step uses them.

```bash
REPO=OWNER/NAME     # the repository the pull request goes to: check `git remote -v`; in a fork, the fork
gh repo view "$REPO" --json defaultBranchRef,visibility,owner -q '"\(.defaultBranchRef.name) \(.visibility) \(.owner.login)"'
DEFAULT="$(gh repo view "$REPO" --json defaultBranchRef -q .defaultBranchRef.name)"
gh api "repos/$REPO/rules/branches/$DEFAULT" --jq '.[] | select(.type == "required_status_checks") | .parameters'
gh api "repos/$REPO/branches/$DEFAULT/protection/required_status_checks" --jq .contexts  # 404: no classic protection
grep -rhE '^\s*-?\s*uses:' .github/workflows | sort | uniq -c                              # how actions are pinned
grep -rnE "concurrency|paths-ignore|paths:" -A2 .github/workflows                          # cancellation, path filters
grep -rln zizmor .github .pre-commit-config.yaml 2>/dev/null                                # rejects tag references
ls .github/workflows AGENTS.md CLAUDE.md CONTRIBUTING.md AI_POLICY.md .github/AI_POLICY.md \
   .github/pull_request_template.md .github/PULL_REQUEST_TEMPLATE* uv.lock tox.ini noxfile.py pyproject.toml \
   .pre-commit-config.yaml 2>/dev/null
grep -n "requires-python" pyproject.toml 2>/dev/null
OWNER="$(gh repo view "$REPO" --json owner -q .owner.login)"
gh api "orgs/$OWNER/actions/runner-groups" --jq '.runner_groups[] | {name, visibility, allows_public_repositories}'
```

In a clone of a fork, `gh` defaults to the upstream repository, so name `$REPO` every time: `--repo "$REPO"` for
`gh run`, `gh workflow` and `gh pr`; as the argument of `gh repo view`; in the path of `gh api`.

- **Default branch** (`$DEFAULT` below). Do not assume `main`.
- **Required check** (`GATE`), decided by this one rule:
  1. A ruleset or branch protection names a check: `GATE` is that exact job name.
  2. You cannot see every setting: a lookup failed with 403, or both came back empty while
     `gh api "repos/$REPO" --jq .permissions.admin` is not `true` (branch protection is hidden from non-admins).
     Run `gh pr checks NUMBER --repo "$REPO" --required` on any open pull request. If that is empty too, ask the
     human which check is required; do not guess.
  3. Nothing is required and the main workflow has an aggregate job (`ci-esta adoption` lists it as the gate
     candidate): `GATE` is that job. Tell the human to make it required.
  4. Nothing is required and there is no aggregate job: add one named `Validation gate` in step 5, use it as `GATE`,
     and tell the human to make it required.

  A required check in a workflow with `paths-ignore` or `paths` never reports on a pull request that touches only
  the ignored files, so GitHub blocks that pull request waiting for it. Before you tell the human to make a gate
  required, make sure its workflow runs on every pull request: remove the path filter from that workflow's
  `pull_request` trigger (a `push` filter can stay; required checks gate pull requests), or select
  lanes with pytest-selective so the gate always runs and judges the skipped work.
- **Pinning policy.** Reference CI-esta actions by the major tag, `gigaverse-app/ci-esta/actions/NAME@v1`, so
  releases reach the repository without edits, even when its other actions are SHA-pinned. Use
  `@<sha> # vX.Y.Z` only when the repository's own tooling rejects tags: zizmor (its `unpinned-uses` audit) or an
  all-SHA policy enforced in CI. Resolve the sha of the latest release with
  `gh api repos/gigaverse-app/ci-esta/commits/vX.Y.Z --jq .sha`. For third-party actions (checkout, setup-python,
  upload-artifact), copy the reference the repository already uses, SHA or tag; that includes the
  `upload-artifact` line of the observer in step 5.
- **Action update tools.** A tool that rewrites action references but is not enforced in CI does not change the
  rule above: keep `@v1`, and tell the human how the tool treats it. Dependabot leaves `@v1` alone until a `v2`
  exists. Renovate pins digests only with `pinDigests` (or the `helpers:pinGitHubActionDigests` preset); add a
  `packageRules` entry with `"matchPackageNames": ["gigaverse-app/ci-esta"]` and `"pinDigests": false`. gha-update
  (`[tool.gha-update]` in `pyproject.toml`, often `tox -e update-actions`) has no exclusion: it rewrites `@v1` to a
  SHA, or with `tag-only = ["gigaverse-app/ci-esta"]` to the newest exact tag such as `@v1.13.0`. Name that choice
  for the human; do not add the setting yourself.
- **AI and attribution policy.** Read AI_POLICY.md, CONTRIBUTING and the pull request template. If they forbid
  `Co-authored-by` lines, AI attribution or AI-written PRs, follow them exactly, or stop and tell the human.
- **Project tooling.** `uv.lock` present: `setup-cached-uv` is available. No `uv.lock` (tox, nox, pip): keep the
  existing Python setup steps; `setup-cached-uv` runs `uv sync --locked` and fails without a lock.
- **Python floor.** CI-esta itself needs Python 3.11+. Actions install their own runtime, so the floor matters only
  where CI-esta runs inside your environment: the pytest completion-receipt plugin. If the project tests versions
  older than 3.11, use no receipts in those jobs (step 4).
- **Visibility and runner groups.** For a public repository, larger runners work only if their runner group has
  `allows_public_repositories: true`. A 403 means you cannot see the groups, not that there are none; a 404 means
  `$OWNER` is a user account, which has no runner groups. If larger runners are unavailable, measure
  standard-runner layouts only and record the reason.
- **Concurrency.** Note any `cancel-in-progress` group keyed by branch or workflow; step 6 must dispatch runs one
  at a time because of it.

*Check:* every bullet above has a written answer.

## 2. Install and diagnose

```bash
uv tool install --upgrade --refresh 'ci-esta[selection]>=1.57,<2'   # or: pipx install --force 'ci-esta[selection]>=1.57,<2'
ci-esta --version                                                     # expect ci-esta 1.57.0 or newer
export GH_TOKEN="$(gh auth token)"
ci-esta doctor --root . --repository "$REPO"                          # measured waste + step breakdown + static bottlenecks in one shot
ci-esta adoption --root .                                             # full static workflow & gate inventory
```

Start with `ci-esta doctor --root . --repository "$REPO"` (or `ci-esta doctor --root .` if API access is
unavailable) so you see measured avoidable waste, intra-job step overhead (containers, setup, cache, queue),
and static workflow defects ranked in one pass before editing any workflow.

Act on each suggestion or record why not: after checking the evidence (run timings, required checks, how a
verdict fails), add an entry with a `reason` to `.github/ci-esta-reviewed.yaml` so the next reader sees the
decision instead of the same open advice. Delete entries the report lists as stale.

`--refresh` makes uv re-read the package index: without it, uv's cache can miss a release published in the last
few minutes and report that only older versions exist. `--upgrade` replaces an older installed copy. If
`ci-esta --version` prints a usage message or a version below the floor, an older copy is earlier on `PATH`
(releases before 1.11 have no `--version`): check `command -v ci-esta` against `uv tool dir --bin`, and use the
newer one. An old copy gives old advice, such as SHA-pinning CI-esta actions.

If the shell says `ci-esta: command not found`, add uv's tool directory to `PATH` for this shell:

```bash
export PATH="$(uv tool dir --bin):$PATH"                  # Linux, macOS
export PATH="$(cygpath -u "$(uv tool dir --bin)"):$PATH"  # Git Bash on Windows
$env:PATH = "$(uv tool dir --bin);$env:PATH"              # PowerShell
```

Or skip the install and prefix each command with `uvx --refresh --from 'ci-esta[selection]>=1.57,<2'`, for example
`uvx --refresh --from 'ci-esta[selection]>=1.57,<2' ci-esta doctor --root .`. The `selection` extra is required for
`ci-esta check-workflow`, `ci-esta lanes` and `ci-esta-pytest`; without it they exit and print the install command.

Expected: a pinning line, one line per workflow with its triggers, job count and aggregate gate candidate, the
matrix and test jobs, `not behind the gate: ...` when some jobs cannot fail the gate, suggestions such as
`gate-indirect` (a gate that reaches test jobs only through an `if: always()` job) or `matrix-setup`, and numbered
next steps with the exact `gh run list` and `ci-esta report` commands. It reads files only and changes nothing.
Its first line reports `timing retention`: pytest uses `history-key`; native Bun execution uses
`timing-history`. These are scheduling inputs, not execution receipts. A configured input is only a
static hint: verify successful-only writes and restoration in a later hosted run. A missing input
identifies work remaining for full adoption; it does not authorize omitting learned scheduling.

When adopting shared timing history, default to the last green validation of a merged PR.
Follow [merged-PR timing promotion](https://ci-esta.readthedocs.io/en/latest/docs/merged-pr-evidence/):
upgrade CI-esta in the pytest environment and use the existing learn/restore actions with one history key.
The default path stamps JUnit at execution and admits merged evidence during restore, without a new workflow.
Use the explicit collector only for custom gate/shard contracts or immediate durable publication.
Working or abandoned PRs never update shared history. Do not rerun tests on every main push merely to learn
their timings. Preserve source run/attempt timestamps, exact expected shards and the complete-file contract;
never import a duration snapshot containing inherited history. Keep full checkpoints for unobserved files,
and prove hosted publication followed by restoration under an experimental key before removing an existing
learning path. Uncertain/partial rerun provenance retains the old baseline; timing data never grants test reuse.

*Check:* the main workflow and `GATE` are identified by the rule in step 1. With a required check, it is `GATE`
even when the gate candidate differs. Without one, `GATE` is the gate candidate, or `Validation gate` when the
output says `aggregate gate: none found`.

## 3. Measure

```bash
export GH_TOKEN="$(gh auth token)"    # any token with actions:read and contents:read on the repository
BASELINE_BRANCH="$DEFAULT"            # or the throwaway branch, when you make the baseline yourself (below)
gh run list --repo "$REPO" --workflow WORKFLOW_FILE --branch "$BASELINE_BRANCH" --status success --limit 3 \
  --json databaseId,headSha,attempt
ci-esta report --repository "$REPO" --run-id RUN_ID --run-attempt 1 --gate 'GATE' --critical-path \
  --output-dir report-RUN_ID
```

Report two or three successful attempt-1 runs: one run is noise. Each writes `report-RUN_ID/ci-observability.json`,
`.md` and `.prom` and prints a one-line summary.

If the default branch has no successful run of the workflow (a new fork, or a red branch), make the baseline yourself:
open a throwaway draft pull request from `$DEFAULT` that changes one file the workflow does not ignore, and push an
empty commit (`git commit --allow-empty`) for each further run, until two or three attempt-1 runs succeed. That is
the unchanged workflow on your runners; set `BASELINE_BRANCH` to the throwaway branch to list its runs. Make the
change one the repository's own hooks accept, such as a comment line in a test file, and run its pre-commit hooks
first: a stray blank line at the end of a file can fail an `end-of-file-fixer` hook and turn the baseline red. Runs
in the upstream repository are context only, never the baseline. Close the throwaway pull request and delete its
branch afterwards.

If the unchanged workflow fails there too (the default branch is red), that first failing run is the proof the
ground rules ask for. Fix the failure in its own commit, put that same commit on both the throwaway baseline branch
and your pull request branch, and measure from there; the pull request names the commit, and the comparison leaves
it out.

If `GATE` is a `Validation gate` you have not added yet, the baseline has no gate: report each baseline run with
`--gate` naming the job that finished last in that run, which can differ from run to run:
`gh run view RUN_ID --repo "$REPO" --json jobs -q '[.jobs[] | select(.completedAt != null)] | max_by(.completedAt) | .name'`.

Expected: `"collection_status": "complete"` and the gate `"matched": true` in the JSON. `unavailable` means the
token or run ID is wrong; `matched: false` means `GATE` is not the job's exact name; `partial` lists its reasons in
`collection_errors` and in the summary line. Fix these before reading numbers. Read these fields ([all fields](https://ci-esta.readthedocs.io/en/latest/docs/github-actions-observability.md#report-json-fields)):

| Field | Use it for |
| --- | --- |
| `provenance.run_id`, `.run_attempt`, `.head_sha` | The identity to cite with every number |
| `required_gates[].elapsed_from_creation_seconds` | Time to the required check: what a PR author waits |
| `runner_cost.raw_runner_seconds` | Summed job time: what the runners spend |
| `latest_attempt_jobs[].wall_seconds` and `.steps[].wall_seconds` | Which jobs are long, and setup versus test steps |
| `critical_path.execution_path`, `.execution_seconds` | The chain that decides the gate time; only it shortens the wait |
| `workflow_job_admission_delay_seconds` | Waiting before the *first* job starts; other jobs can wait longer |
| `longest_job_queue_seconds`, `longest_job_queue_name` | The longest wait for a runner, such as a macOS job |

*Check:* a baseline table with each run's ID, attempt, head, gate time, runner seconds and job count.

## 4. Implement the requested adoption scope

Enable affected-test selection for ordinary source changes by default. Use
[Bun native selection](https://ci-esta.readthedocs.io/en/latest/docs/bun-test-selection.md),
[Rust / Cargo test selection](https://ci-esta.readthedocs.io/en/latest/docs/rust-test-selection.md),
or pytest-selective, preserving discovery, preloads, contracts and full checkpoints.
Skipping only documentation changes does not satisfy this requirement. Reserve
full fallback for actual uncertainty, global inputs and explicit checkpoints.

For full adoption, use the [capability checklist](https://ci-esta.readthedocs.io/en/latest/docs/tutorials/adoption-checklist.md)
and implement every applicable item. Use measurements to choose the order and
configuration, not to omit selection, reuse, timing feedback, reporting or telemetry.
For a narrowly requested optimization, choose the measured change within that scope.
Apply the gate repair whenever needed, alongside the requested capabilities.

| The report shows | Do | Recipe |
| --- | --- | --- |
| `gate-indirect` or test jobs `not behind the gate` | Put those jobs in the gate's `needs`; prove with a failing probe (step 6). Do this in addition to any row below. | [Gates](https://ci-esta.readthedocs.io/en/latest/docs/selected-gates.md) |
| Many short matrix jobs; each job's setup steps take about as long as its test steps | Pack several matrix entries per runner with `plan-runner-pools` (tox, nox or uv) | [Pack matrix jobs](https://ci-esta.readthedocs.io/en/latest/docs/pack-matrix-jobs.md) |
| Dependency installation dominates, and `uv.lock` exists | Replace Python, uv and install steps with `setup-cached-uv` | [Environment cache](https://ci-esta.readthedocs.io/en/latest/docs/environment-cache.md) |
| A Lean proof build spends most of its time hydrating dependencies on ephemeral Linux runners | Measure `lake build` through its proof checks. Try `restore-lean-packages` with an operator-provisioned seed and keep the existing hydration path on misses. | [Lean dependencies](https://ci-esta.readthedocs.io/en/latest/docs/lean-packages.md) |
| Dependency installation dominates, no `uv.lock` | Keep the setup; enable the existing tool's cache (`astral-sh/setup-uv` `enable-cache`, `setup-python` `cache`) | [Environment cache](https://ci-esta.readthedocs.io/en/latest/docs/environment-cache.md) |
| One long pytest job on the critical path | Duration-balanced file shards with completion checks (needs Python 3.11+ in that job for receipts; otherwise split by test directory or environment and gate each job) | [Shard recipe](https://github.com/gigaverse-app/ci-esta/blob/v1/examples/pytest-shards/README.md) |
| The tests themselves take the time, also after sharding | List slow tests and repeated setup with `ci-esta-pytest slow`, then judge each by the guide; removing a test stays the human's decision | [Test review](https://ci-esta.readthedocs.io/en/latest/docs/test-review.md) |
| Unrelated jobs run on documentation-only PRs | Whole-lane selection with pytest-selective; keep the existing gate name | [Skip unrelated CI](https://pytest-selective.readthedocs.io/en/latest/docs/tutorials/skip-unrelated-ci/) |
| Overlapping runs for the same PR (`overlapping_prior_runner_cost`) | Add or scope a `concurrency` group to the PR and workflow; keep full and scheduled runs | [Critical path](https://ci-esta.readthedocs.io/en/latest/docs/critical-path.md) |
| Identical declared work repeats after it already passed | Scaffold per-lane `lanes-config` + `receipts` with `ci-esta add evidence-reuse`, verify zero hidden failures with `ci-esta replay --strict`, and test eligible + changed-input controls | [Evidence reuse](https://ci-esta.readthedocs.io/en/latest/docs/evidence-reuse.md) |
| `coarse-lane-inputs`, `overbroad-global-inputs`, or `per-lane-receipt-mismatch` in `ci-esta doctor` / `adoption` | Migrate multi-lane reuse to `.github/ci-lanes.json` with narrow `global_inputs` and plural `outputs.receipts`; verify with `ci-esta replay --strict` | [Lane input scoping](https://ci-esta.readthedocs.io/en/latest/docs/evidence-reuse.md#guarding-lane-input-scoping-and-receipts) |
| `service-container-overhead` or slow `Initialize containers` in `ci-esta doctor` | Replace Docker `services:` Postgres with `setup-native-postgres@v1` (2-5s) where applicable, or gate the job with `resolve-lane-evidence` / `plan-work` | [Quickstart](https://ci-esta.readthedocs.io/en/latest/docs/quickstart.md) |
| `gha-cache-in-shell` or `reuse-after-merge-starves-cache` in `ci-esta doctor` / `check-repo` | Add `crazy-max/ghaction-github-runtime@v3` before shell `docker buildx --cache-from type=gha`, and warm Docker base stages on PR misses with `docker-stage-key@v1` | [Evidence reuse](https://ci-esta.readthedocs.io/en/latest/docs/evidence-reuse.md) |
| Jobs rerun although "nothing relevant changed" | Keep whole-tree receipts. First look for the same code running twice, on label, body-edit or push-after-merge events. Narrow inputs only after pricing the saving (minutes times runner price, and seconds to green) and replaying past runs to see which failures the narrower list would hide. If it is not worth a day of work, stop. | [Whole tree](https://ci-esta.readthedocs.io/en/latest/docs/evidence-reuse.md) |
| `no-cancel-rule`, `push-and-pull-request`, `no-time-limit` or `install-without-cache` in `ci-esta adoption` | Check the finding against completed runs, then change the workflow. Never cancel deploys, publishing or default-branch runs. | [Workflow waste](https://ci-esta.readthedocs.io/en/latest/docs/workflow-waste.md) |
| `path-list-gap` in `ci-esta adoption` | Check whether another job covers a change to each named file; if none does, add it to the list | [Path lists](https://ci-esta.readthedocs.io/en/latest/docs/evidence-reuse.md) |
| Nothing dominates, or the critical path is a single unavoidable job | Retain reporting and complete the requested capability checklist; make no unsupported savings claim | |

Runner capacity and process count are separate choices: do not turn 16 local workers into 16 hosted jobs, and
remember larger runners are billed even for public repositories.

Packing adds a `plan` job that runs before the packed tests, one after the other (about 10 s in the itsdangerous
trial), so time to `GATE` can grow by a few seconds while runner seconds fall. Packing succeeds when runner seconds
fall and the median time to `GATE` stays inside the old layout's same-head range. Report both numbers either way,
including a small gate-time cost.

*Check:* selection is active by default; the requested capability inventory is implemented and verified, or has explicit concrete blockers. For a narrow optimization, identify the measured change.

## 5. Implement

- **Scaffold before hand-writing boilerplate.** Generate error-proof starter workflows and snippets with:
  - `ci-esta init observer --root . --write` (pass `--no-sticky` unless the human asked for PR sticky comments)
  - `ci-esta add evidence-reuse --root .` (emits per-lane `lanes-config`, plural `receipts`, narrow `global_inputs` guidance, required read permissions, and a double-quoted `PR evidence #...` marker)
  - `ci-esta add lint-ci-code`, `ci-esta add measure-runner-cpu`, and `ci-esta init weekly-checkpoint --root . --write`
- Match the repository: its test runner (tox, nox, uv, pytest), its setup actions, its pinning policy, its job
  names and its workflow file extension (`.yml` or `.yaml`; name new files the same way). Copy the recipe's
  commands, not its interpreter versions, paths or environment names. For tox, list the environments with
  `tox list` and select them by their own names, for example `-e py3.13,py3.12`; `-f 3.13` matches only
  environments with a `3.13` factor, such as `3.13-tests`, not `py3.13`.
- **Packing with several operating systems.** Every runner in one packed job uses the same `runs-on`, so pack only
  entries that run on the same image. Plan one set of pools per operating system (one `plan-runner-pools` step and
  one packed job each), and keep an entry that needs a different image (a Python version only `ubuntu-24.04`
  still provides, or a single Windows or macOS entry) as its own job, for example through `matrix.include`. Every
  one of those jobs goes in the gate's `needs`.
- **Keep the existing aggregate job and its name.** If `GATE` is an aggregate job, wire new jobs into its `needs`.
  If step 1 chose a new `Validation gate`, add it to the workflow that runs the tests, needing every job that must
  pass:

```yaml
  validation-gate:
    name: Validation gate
    needs: [tests, typing]   # every validation job in this workflow
    if: ${{ !cancelled() }}
    runs-on: ubuntu-latest
    steps:
      - uses: gigaverse-app/ci-esta/actions/validation-gate@v1
        with:
          needs: ${{ toJSON(needs) }}   # every need must succeed; failed, cancelled or skipped jobs fail the gate
```
- **Rust / Cargo workspaces.** Start from `ci-esta init cargo` (generates `.github/workflows/rust-ci.yml`
  with toolchain detection from `rust-toolchain.toml`, `plan-work`, scoped `check`, `run-cargo-tests`,
  fail-open guards, and `validation-gate`) and follow
  [Rust / Cargo test selection](https://ci-esta.readthedocs.io/en/latest/docs/rust-test-selection.md)
  for toolchain/MSRV rules, nextest JUnit/sharding setup, and caching. In particular:
  - Pass `install-cargo-selective: 'true'` on `plan-work@v1` and `run-cargo-tests@v1` (or call
    `gigaverse-app/ci-esta/actions/setup-cargo-selective@v1` directly in standalone jobs) instead of
    copy-pasting `curl | tar` installers; `run-cargo-tests@v1` also installs `cargo-nextest` when missing.
  - Pass `lanes-config: .github/ci-lanes.json` (with explicit `global_inputs` and closed per-lane `inputs`,
    not bare `{"extends": "workflow"}`) to `resolve-lane-evidence`, and guard lanes fail-open with
    `toJSON(fromJSON(needs.plan.outputs.lanes || '{}').<lane>) != 'false'` (bare `!= false` skips when
    GitHub coerces `null` to `0`). Keep `if: ${{ !cancelled() }}` on `validation-gate`.
  - Generate starter templates with `ci-esta cargo-declarations --scaffold` (conservative `inputs: ["//**"]`,
    never `inputs: []`), narrow each reader after review, and stage new `.gv-dependencies.yaml` manifests
    with `git add` before running `ci-esta cargo-declarations --strict`.
  - Configure Rust caching cleanly: use `cache-workspace-crates: true` on multi-crate workspaces (or
    `sccache` for `-p <subset>` scoped PRs across feature-unification hashes), give each job/feature profile
    its own `shared-key`, and set `save-if: ${{ github.ref == 'refs/heads/main' }}` on `Swatinem/rust-cache@v2`.
  - Quote `- name: "PR evidence #${{ ... }}"` in YAML, pass `output: ${{ runner.temp }}/previous-failures.txt`
    to `resolve-previous-failures`, upload `ci-work-selection.json` separately from `junit*.xml`, and pass
    `required-gates-json: '[{"kind":"actions_job","job_name":"Validation gate"}]'`.
  - On archive-backed shard jobs, pass `shard-plan:`, `shard-index:`, `extract-to: ${{ github.workspace }}`
    (for compile-time `CARGO_BIN_EXE_*`/`CARGO_MANIFEST_DIR`), scope `previous-failures` to shard `1` only,
    and skip `Swatinem/rust-cache@v2`. Keep a separate `check` lane for `test = false` targets.
- **Same-head control.** When the change is the workflow layout itself, add a `workflow_dispatch` input that
  reproduces the old layout (for example `entries-per-runner: '1'`), so step 6 can compare both on one commit.
- **Reporting observer**, outside the gate. Prefer `ci-esta init observer --root . --no-sticky --write`
  (or `--sticky` when the human asks for PR sticky comments). Save as `.github/workflows/observe-ci.yml`
  (`.yaml` if the repository uses that), with `CI` set to the workflow's `name:` and `GATE` to the required
  job's exact name. Always use `cancel-in-progress: false` on a shared `head_branch || id` concurrency group
  when posting sticky PR comments so an older update never overwrites a newer one and `requested`/`completed`
  events stay serialized even when GitHub omits `workflow_run.pull_requests`:

```yaml
name: CI report
on:
  workflow_run:
    workflows: [CI]
    types: [completed]
permissions: {}
jobs:
  report:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    concurrency:
      group: ci-esta-publish-${{ github.repository }}-${{ github.event.workflow_run.head_branch || github.event.workflow_run.id }}
      cancel-in-progress: false
    permissions:
      actions: read        # the observed run's jobs, steps and artifacts
      checks: read         # check runs for the required gate
      contents: read       # the observed workflow file, for its needs graph
      pull-requests: read  # resolve the run's PR; no comment is posted
    steps:
      - uses: gigaverse-app/ci-esta/actions/ci-observability@v1
        with:
          github-token: ${{ github.token }}
          run-id: ${{ github.event.workflow_run.id }}
          run-attempt: ${{ github.event.workflow_run.run_attempt }}
          commit-sha: ${{ github.event.workflow_run.head_sha }}
          pull-request-number: ${{ format('{0}', github.event.workflow_run.pull_requests[0].number || '') }}
          required-gates-json: '[{"kind":"actions_job","job_name":"GATE"}]'
          analyze-critical-path: 'true'
          post-sticky: 'false'
      - uses: actions/upload-artifact@v7
        if: always()
        with:
          name: ci-report-${{ github.event.workflow_run.id }}-${{ github.event.workflow_run.run_attempt }}
          path: |
            ci-observability.json
            ci-observability.md
            ci-observability.prom
          if-no-files-found: error
```

  It checks out and runs nothing from the observed run. Write `actions/upload-artifact` with the reference the
  repository already uses for it, SHA or tag; only the CI-esta action stays `@v1`. If the repository runs zizmor, add
  `# zizmor: ignore[dangerous-triggers]` above `workflow_run` with that reason. Post PR comments
  (`post-sticky: 'true'`, `pull-requests: write`, and `types: [requested, completed]` via `ci-esta init observer`)
  only if the human asks for them; `ci-observability@v1` auto-resolves the PR when GitHub omits
  `workflow_run.pull_requests`.
- Full adoption selects the applicable capabilities above. For narrower reporting-only tasks, keep the requested scope. Do not reinterpret full adoption as reporting-only.

*Check (mandatory gate before pushing or opening the PR):* the repository's own workflow linters pass
(`actionlint`, `zizmor` or pre-commit, whichever it uses), and ALL of the following pass cleanly:

```bash
ci-esta check-repo --root . --strict
ci-esta doctor --root .
ci-esta check-workflow --workflow .github/workflows/FILE.yml --gate 'GATE'
```

When introducing or editing `.github/ci-lanes.json`, also run
`ci-esta replay --root . --history runs.jsonl --lanes-config .github/ci-lanes.json --strict` and confirm 0 hidden
historical failures. `check-repo --strict` validates workflow policy, effective permissions, `lanes-config`
soundness, per-lane receipt wiring, cache starvation, stale reviews, and gate coverage in one pass.

## 6. Verify

Push the branch, then:

1. **Same head, both layouts.** Dispatch the new workflow on the PR branch with the old-layout input and with the
   new default, two or three runs each:
   `gh workflow run WORKFLOW_FILE --repo "$REPO" --ref BRANCH -f entries-per-runner=1`. Dispatched runs on one
   branch share the workflow's concurrency group, so wait for each run to finish before dispatching the next, or
   the next one cancels it.

   The old-layout input reproduces the old *job graph*, not the old workflow: each job still runs the new steps
   (the `plan` job, the gate, any `--result-json` or artifact upload). So report three rows: the unchanged
   workflow from step 3 (BEFORE, its own head), the old-layout input and the new default (both on this head).
   Credit the optimization only with the change from the old-layout input to the new default. Attribute the change
   from BEFORE to the old-layout input to the added jobs and steps plus run-to-run noise, and say so; if one job's
   steps sum to clearly more than in BEFORE, name the added step.
2. **Report every run** with `ci-esta report ... --gate 'GATE' --critical-path`, as in step 3.
   On CI-esta 1.17.3+, pass the observer's exact artifact names with
   `--work-selection-artifact`, `--lane-selection-artifact` and/or
   `--test-selection-artifact` as applicable. Omitted artifact inputs leave
   selection unavailable in CLI reports; they do not mean the source run lacked a plan.
3. **Preserve inventory; prove selection.** Compare the candidate full checkpoint with the original native
   command, entry by entry: environments, suites, files, preloads, isolation, coverage and outcomes.
   For layout-only changes, execution inventory must also match. For affected-test selection, fewer executed
   tests are expected: retain the unchanged complete inventory, selected identities, dependency explanations,
   contract tests and fresh execution evidence. Compare successful full and selected controls on the same head;
   prove ordinary source edits select affected tests, while global inputs and uncertainty trigger full execution.
   Never count removed tests or narrowed discovery as selection savings.
4. **The gate still fails.** On a throwaway branch, add a test that fails in exactly one job: one CPython version
   that runs nowhere else (for example `assert sys.version_info[:2] != (3, 12)`), not PyPy and not a version that
   another operating system also runs. Confirm `GATE` fails; every extra failing job costs another rerun. Run the
   same probe on the default-branch layout if you fixed a gate gap, to show the difference. Delete the throwaway
   branches afterwards.
5. **Ignore cancelled and rerun attempts** in the comparison; mention them when discussing total cost.

The reporter itself runs only from the default branch (`workflow_run` uses the default branch's copy), so it does
not run on this PR. The CLI produces the same report meanwhile.

*Check:* a BEFORE/AFTER table with run links for every layout, an inventory table that matches, and the probe
result.

## 7. Open the pull request and stop

Confirm `ci-esta check-repo --root . --strict` and `ci-esta doctor --root .` pass cleanly before opening the PR.
Use the repository's pull request template and attribution rules. The body states what changed and why (BEFORE/AFTER
of the job layout), the measured table, the inventory comparison, the probe, and what was not measured.

Then stop and hand these to the human, by name:

- Merge the pull request. The observer starts reporting only after it reaches `DEFAULT`.
- Make the new aggregate job a required check, if you added one.
- Runner-group or larger-runner changes, if larger runners were blocked.
- PR comment permissions, if they want sticky reports.

Never merge it yourself.

## 8. Final report

Reply with exactly these fields:

```text
Pull request: URL (draft)
Change: one sentence; recipe used
Baseline runs: RUN_ID/attempt/head ... (default branch, before)
Candidate runs: RUN_ID/attempt/head ... per layout (same head)
Time to GATE: before median (range) -> after median (range)
Runner seconds: before median -> after median (raw_runner_seconds); rounded minutes before -> after
Jobs: before -> after
Inventory: unchanged / differences
Gate probe: run link, result
Not measured: item and why (for example larger runners blocked by runner-group policy)
Human actions: merge; required check; settings
```

## Rules that keep the numbers honest

- Keep the reporter outside the validation gate's dependencies; its runner time is still reported separately.
- When splitting or moving jobs, resolve the tested commit once and pass that immutable SHA to execution,
  collection, replay-fixture preparation and every evidence consumer. Reuse the workflow's existing revision
  output; do not copy PR-head/merge expressions into each job. A PR head, synthetic merge commit and mutable
  branch name are different identities. Preserve the workflow's choice of head or merge testing.
- Check the complete producer-to-consumer chain with distinct PR-head and merge SHAs, plus branch-override and
  non-PR controls. Verify the report accepts an artifact from the tested SHA and explains a mismatched artifact.
  Green test gates alone do not validate a reporting job outside that gate. Do not fix a mismatch by relabeling
  old evidence or disabling revision validation. See the [revision checklist](https://github.com/gigaverse-app/ci-esta/blob/main/docs/tutorials/adoption-checklist.md#keep-one-tested-revision-across-jobs).

- Never equate selected with executed, skipped tests with saved time, or a green old run with proof for new work.
- Test selection and completion-receipt reuse are different savings; attribute each to what produced it.
- Unknown timings and unknown prices stay unknown, never zero. Rounded minutes and dollars are estimates, not
  invoices; use `runner-sku-rates-json` with real rates for larger runners. Enable `runner-pricing-plugins: auto`
  to price Jog jobs by the second when their runner names and labels match, or `namespace` for exact Namespace labels. Then pass a read-only `JOG_TOKEN` to include Jog host CPU/memory/disk/I/O telemetry and
  30-day right-sizing advice (`ci-esta jog advice`). Both `setup-cached-uv` and `setup-cached-bun` default to
  `cache-backend: auto`, using native Jog archives with `zstd` on Jog and `actions/cache` elsewhere. Set
  `cache-backend: actions` to retain existing stock archives on Jog. Exact `.venv` hits skip uv's download cache.
- Completion receipts are written by the pytest plugin after every required test, never by `echo $?`. An aggregate
  gate fails on missing, failed, cancelled or unexpectedly skipped prerequisites.
- If API access is unavailable, prepare the change and the exact `ci-esta report` commands and mark live impact
  unmeasured. Do not substitute test counts for measured time.

More depth: [quickstart](https://ci-esta.readthedocs.io/en/latest/docs/quickstart.md),
[action reference and pinning](https://ci-esta.readthedocs.io/en/latest/docs/actions.md),
[runner capacity](https://ci-esta.readthedocs.io/en/latest/docs/runners-and-diagnostics.md),
[selection and evidence policy](https://ci-esta.readthedocs.io/en/latest/docs/test-selection-policy.md).
