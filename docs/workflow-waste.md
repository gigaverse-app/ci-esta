# Remove waste that the workflow file shows

`ci-esta adoption --root .` also reads your workflow files for five causes of
wasted runner time. They apply to any language and test runner, and need no
CI-esta action:

| Suggestion | What the file shows | What to change |
| --- | --- | --- |
| `no-cancel-rule` | A new push starts a run and nothing stops the one it replaced | Add a `concurrency` group with `cancel-in-progress` for pull requests |
| `push-and-pull-request` | A push to a pull request's branch starts the workflow twice | Limit `push` to the default branch, and the tags and branches that need it |
| `no-time-limit` | Jobs without `timeout-minutes`, which GitHub stops only after 6 hours | Set about twice the longest time the job takes |
| `install-without-cache` | A step installs dependencies and no step restores a cache | Turn on the setup action's cache, or use a [CI-esta cache action](environment-cache.md) |
| `gha-cache-in-shell` | A `run:` step calls `docker build`/`buildx` with `type=gha` without exposing the Actions cache runtime env | Switch to `docker/build-push-action` or add `crazy-max/ghaction-github-runtime` earlier in the same job |

The command reads files only. It does not know how often a problem happened or
what it cost, so [measure completed runs](ci-optimization.md#investigate-many-runs)
before and after a change.

```yaml
concurrency:
  group: ci-${{ github.workflow }}-${{ github.head_ref || github.run_id }}
  cancel-in-progress: true
```

Here only pull request runs share a group. Every other run has a group of its
own, so runs on the default branch finish. Do not cancel runs that deploy,
publish or change a database.

## When it says nothing

A check stays silent when the file cannot answer, or when you already did:

- The workflow, one of its jobs or a workflow it calls sets
  `cancel-in-progress: false`. A missing setting is still reported.
- The workflow calls one in another repository, or one that cannot be read. The
  cancel rule may be there.
- Every job has a condition on the event, so the push run may do different work.
- A job uses a local action, which may restore a cache, or a self-hosted runner,
  which may keep its files.
- An expression sets the value. Expressions are not evaluated.

## Keep a decision

If a finding is intended, [record it with a reason](tutorials/adoption-checklist.md#1-record-a-useful-baseline)
in `.github/ci-esta-reviewed.yaml`.
