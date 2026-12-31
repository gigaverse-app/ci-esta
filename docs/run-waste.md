# Find wasted runner time in past runs

One command lists the runner time that a small change to your workflows would have
avoided, over weeks of runs, and ranks the changes by what each saves. It reads saved
runs and your checkout, uses no network and never changes a workflow.

```bash
export GH_TOKEN="$(gh auth token)"
ci-esta runs --repository OWNER/NAME --since 30d --runners > runs.jsonl
ci-esta waste runs.jsonl --root .
```

`--runners` adds the labels and steps that prices and most checks need, at one request
or more per run. [Read many runs](ci-optimization.md#investigate-many-runs) explains the
other levels of detail. The report ends with **Not checked**: which facts were missing,
and the command that adds them. A cost that is not known reads `unknown`, never $0.

The start of a report, with made-up numbers:

```markdown
| Amount | Runner time | Billed minutes | Estimated cost |
| --- | ---: | ---: | ---: |
| Used | 59m 45s | 61 | $0.37 |
| Used per 30 days | 2h 59m 15s | 183 | $1.10 |
| Fixes save up to | 30m 0s | 30 | $0.18 |
| Fixes save up to, per 30 days | 1h 30m 0s | 90 | $0.54 |

| # | What was wasted | Workflow | Runs | Runner time | Billed minutes | Estimated cost | Example runs |
| ---: | --- | --- | ---: | ---: | ---: | ---: | --- |
| 1 | Same code again | `.github/workflows/ci.yml` | 1 | 10m 0s | 10 | $0.06 | 103 (102) |
| 2 | Only documentation changed | `.github/workflows/ci.yml` | 1 | 9m 0s | 9 | $0.05 | 104 |
| 3 | Replaced by a newer push | `.github/workflows/ci.yml` | 1 | 6m 0s | 6 | $0.04 | 101 (102) |
| 4 | Run for both push and pull request | `.github/workflows/ci.yml` | 1 | 5m 0s | 5 | $0.03 | 105 (106) |
```

Open the example runs before you change anything. Every saving is the most a fix can
give, and the report says what the runs cannot show.

## What counts as avoidable

| Cause | What is claimed | What it needs |
| --- | --- | --- |
| Replaced by a newer push | The time a run went on after a newer run of the same workflow, branch and event with another commit began. Not on the default branch, and not when a cancel rule already stopped the run | For pushes, the default branch |
| Run for both push and pull request | The push copy of a job, when pull request jobs of the same commit ran every step it ran | Steps, the default branch |
| Same code again | A push job that passed, when the same job had already passed on exactly the same files in an earlier run, such as the push after a merge. The later job may run no step that the first didn't run | Steps. To compare with pull request runs or other commits, also `--root` and the default branch |
| Only documentation changed | Every job of a run whose changes are all documentation. A pull request is compared with where it left the default branch, a push with the previous push run that had a result | `--root`. For pull requests, also the default branch |

Only first attempts are claimed: somebody asked for each rerun. Scheduled and manually
started runs are never a repeat, and neither is a pull request run, because a new title,
label or base can start it and its jobs may read those. A job that rested on
[reused work](evidence-reuse.md#reuse-after-a-merge) did not run the long step of the
first copy, so it is not claimed either. GitHub's own `Set up job` never counts as that step.

The default branch comes from the checkout, or from the branch of scheduled and
`workflow_run` runs. `--default-branch NAME` sets it.

## Each minute is counted once

One job can have several causes. The fix that saves the most comes first, by dollars, then
billed minutes, then time. Every later row holds only what the rows above it leave, so the
rows add up to the total. On a public repository, where standard runners are free, billed
minutes decide the order.

## Which files are documentation

- Files ending in `.md`, `.mdx`, `.markdown`, `.rst`, `.adoc` or `.asciidoc`.
- Pictures (`.png`, `.jpg`, `.jpeg`, `.gif`, `.svg`, `.webp`, `.drawio`) under a top-level
  `doc`, `docs` or `documentation` folder.
- Files named `license`, `license.txt`, `licence`, `notice`, `authors`, `copying` or `changelog`.

Files in a folder named `test`, `tests`, `testdata`, `fixtures`, `__fixtures__`,
`__snapshots__`, `prompts` or `templates` are not, because programs read them. Neither are
`docs/conf.py`, `mkdocs.yml` or `requirements.txt`.

A name can raise a doubt. When a workflow file, job or step is called something like
"docs", "links", "title" or "commit", or names a tool such as `codespell`, `mkdocs` or
`prettier`, the job may read the documentation, so it is not claimed as documentation-only
work. When one is called "deploy", "publish" or "push", the job is not claimed as a repeat.
Both are listed under **Worth a look** instead. Check the other jobs before you skip them:
one can need documentation files, or publish them, without saying so in its name.

To act on this cause where the checks are required, skip the jobs and keep the workflow:
see [required checks for skipped lanes](selected-gates.md).

## Why some pull request runs stay unknown

GitHub tests a pull request merged into its base branch. The checkout can name those files
only while the base holds nothing that the pull request lacks. Once the default branch has
moved on, the tested files are a merge that no commit records, so nothing is claimed for
the push that follows. The report counts these runs.

A checkout can also be older than the runs, and a force push can drop a commit. When the last
push to the default branch before a pull request run has a commit that the checkout lacks, or
that the default branch no longer holds, the checkout cannot name the files that the run
tested, so it stays unknown too. If the commit is only missing,
[fetch it](#fetch-missing-commits) to check the run.

## What is never counted

**Worth a look** lists work that only you can judge. None of it is in the total, and a job
that a fix above already covers is not listed again:

- Short jobs side by side: each rounds up to a minute, but they may be separate on purpose.
  See [how to pack them](pack-matrix-jobs.md).
- Copies of a matrix: which versions and systems you need is your decision.
- Reruns, failed jobs and cancelled jobs.
- The same pull request commit again: the job may read what changed, such as the title.
- Jobs set aside because of a name.

Dependabot's update runs and Pages builds are left out entirely, because GitHub does not
bill them. Unfinished runs are left out too.

## Amounts for 30 days

The report scales to 30 days when the runs cover at least 6 days, from the first run to the
last. These amounts run a little high, because the time before the first run and after the
last one is not known.

`--plan free|pro|team|enterprise` also estimates the bill of a private repository. It
subtracts the plan's included usage from the 30-day cost: $12 a month for Free, $18 for Pro
and Team, $300 for Enterprise Cloud, as
[GitHub listed them](https://docs.github.com/en/billing/reference/product-usage-included) on
2026-12-24. It assumes that no other repository uses the allowance, and that larger runners
and other providers are paid in full. All costs are estimates from list prices, not a bill.

If the runs do not say whether the repository is private, add
`--repository-private true` or `false`.

## Fetch missing commits

The command never fetches. A commit that is not in the checkout is unknown, and nothing is
claimed from it. This gets the pull request commits that a normal clone lacks:

```bash
git fetch origin '+refs/heads/*:refs/remotes/origin/*' '+refs/pull/*/head:refs/remotes/origin/pull/*'
```

In a shallow clone, add `--unshallow` after `fetch`.

## Use the report in a program

`--json` prints the same report with the schema version `ci-esta/run-waste/v1`. Costs are
decimal strings, and an unknown cost is `null`. Several files can be given, and `-` reads
standard input; a run that appears twice is counted once.

The exit code is 0 whenever a report is printed, also when it found waste. It is 2, with one
line on standard error, when the input or the checkout cannot be used. A time without a time
zone in the input is such an error.
