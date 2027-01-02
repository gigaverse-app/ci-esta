---
title: How CI-esta decides what runs in GitHub Actions
description: How CI-esta plans affected lanes, reuses passing jobs from receipts, can run failed tests first, and keeps one required check honest when jobs are skipped.
---

# How CI-esta works

CI-esta adds a planning job to the start of your GitHub Actions workflow and one required check to the end. The plan decides which jobs, called lanes, a change can affect. The required check, the validation gate, confirms that every skip was planned.

## From push to verdict

```mermaid
flowchart TD
  accTitle: How CI-esta handles a push
  accDescr: plan-work finds the lanes a change can reach. Lanes it cannot reach are skipped. For the others, resolve-lane-evidence looks for a receipt from a passing run with the same inputs. A match means the lane rests. Otherwise the affected tests run. An optional step runs earlier failures first. validation-gate checks every outcome. ci-observability reads the run afterwards and is not part of the gate.
  push["Push or pull request"] --> plan["<b>plan-work</b><br/>Which lanes can this change reach?"]
  plan -->|"not reached"| skip["Lane is skipped"]
  plan -->|"reached"| evidence["<b>resolve-lane-evidence</b><br/>Did these inputs already pass?"]
  evidence -->|"matching receipt"| rest["Lane rests"]
  evidence -->|"no proof"| run["Affected tests run<br/>(optional step: earlier<br/>failures first)"]
  skip --> gate["<b>validation-gate</b><br/>Was every outcome allowed?"]
  rest --> gate
  run --> gate
  gate -.->|"after the verdict"| report["<b>ci-observability</b><br/>Time, runner use, critical path"]
```

| Step | What it does | If it is unsure |
| --- | --- | --- |
| [`plan-work`](../actions/plan-work/action.yml) | Follows the change through imports, packages, declared files and the workflow itself | Selects every lane |
| [`resolve-lane-evidence`](../docs/evidence-reuse.md) | Looks for an earlier pass with the same declared inputs | Runs the lane |
| [`run-cargo-tests`](../docs/rust-test-selection.md), [`run-bun-tests`](../docs/bun-test-selection.md) or [pytest-selective](https://github.com/gigaverse-app/pytest-selective) | Runs the affected tests inside a lane | Runs the whole suite |
| [`validation-gate`](../docs/selected-gates.md) | Passes only if required jobs succeeded and every skip was planned | Fails |
| [`ci-observability`](../docs/github-actions-observability.md) | Reports what ran, how long it took and what delayed the merge | Shows the value as unavailable |

You can adopt each step separately. The report alone changes nothing about what runs.

## When the plan fails, the gate fails

A skipped job normally counts as a pass in GitHub Actions. If a failed planner could skip jobs, it could turn a pull request green. Two rules prevent that:

```mermaid
flowchart TD
  accTitle: What a failed plan does
  accDescr: If planning succeeds, only lanes the plan marks false are skipped, and the gate passes when every other job succeeded. If planning fails, every lane runs so you still see test results, and the gate fails because planning is a required job.
  plan{"Did planning succeed?"}
  plan -->|"yes"| some["Skip only lanes<br/>marked false"]
  plan -->|"no"| all["Run every lane,<br/>so you still see test results"]
  some --> jobs{"Did every other<br/>job succeed?"}
  jobs -->|"yes"| pass["Gate passes"]
  jobs -->|"no"| fail["Gate fails"]
  all --> fail
```

1. **Lanes run when there is no plan.** Each lane starts unless a successful plan said the exact value `false`.
2. **The gate requires the plan itself.** It never accepts a failed, cancelled or missing job, including the planner. It accepts a skipped job only if a successful plan allowed it.

A planner that *succeeds* but cannot narrow the change, for example because Git history is missing, is different. It selects every lane, and the gate can pass once they do. The gate also trusts a successful plan that missed a dependency, so read [what CI-esta cannot see](#what-ci-esta-cannot-see). [Gate configuration and release-only waivers](../docs/selected-gates.md)

## What a receipt proves

You choose which lanes record receipts. In those lanes, the last step records a fingerprint of the files the lane declared as inputs and how it ran. The next run computes the fingerprint again and looks for a match.

```mermaid
sequenceDiagram
  accTitle: How a passing lane is reused
  accDescr: In the first run, the tests lane passes and its last step records a receipt for its inputs. In the next run, the planner computes the receipt again and asks GitHub for a passing job that recorded it. If one exists, the lane rests. If not, the lane runs. The gate accepts either outcome.
  participant First as First run
  participant GitHub as GitHub Actions records
  participant Next as Next run
  participant Gate as Validation gate
  First->>First: Run every required check
  First->>GitHub: Record a receipt as the last step
  Next->>GitHub: Has a job passed with these inputs?
  alt Receipt matches
    GitHub-->>Next: Yes, in this run and job
    Next->>Gate: Lane rests
  else No match, too old, or API error
    GitHub-->>Next: No proof
    Next->>Gate: Lane runs again
  end
```

- The step is last on purpose, so it runs only after every check before it passed.
- The step alone is not proof. A job can still fail after it, for example while cleaning up. CI-esta reuses a receipt only if the step and its whole job succeeded, on the run's first attempt.
- A receipt expires after 24 hours by default, and after 7 days at most.
- A newer failure of the same job can withdraw earlier proof. Which failures count depends on where the proof came from and on the failed job's commit and receipt. [Reuse policy](../docs/evidence-reuse.md#reuse-policy)
- Reruns and pull requests from forks do not reuse receipts.
- After a merge, a lane can rest on `main` only if you set `reuse-after-merge: 'true'`, declared the lane's inputs, marked the pull request's runs, and the merge left those inputs unchanged. [Reuse after a merge](../docs/evidence-reuse.md#reuse-after-a-merge)

[Set up receipts and choose their inputs](../docs/evidence-reuse.md)

## Earlier failures first, if you add the step

Selection runs the tests a change can reach, which may not include the test that failed last time. The optional [`resolve-previous-failures`](../docs/failed-first.md) step reads the JUnit reports of the branch's previous run and lists the files that failed.

- Give the list to the step that runs the tests. Those files then run first.
- Give it to `plan-work` as well. Otherwise a lane that your push does not reach can still be skipped, even if it failed last time.
- The list holds 100 files by default, and it is empty if the previous run uploaded no matching reports.

`ci-esta init cargo` connects the list to its test job, but not to its planner.

## What CI-esta cannot see

Selection and receipts are only as complete as the inputs they know about. CI-esta cannot detect a changed external service, a moved container tag, a rotated secret, or a file that a test reads without an import or a [declaration](../docs/dependency-declarations.md).

Keep a scheduled full run. Manual, scheduled and release runs select everything by default, and [`ci-esta init weekly-checkpoint`](../docs/quickstart.md#diagnose-and-scaffold-in-one-command) creates a weekly one.

## Next

- [Set it up with a coding agent](../skills/ci-esta/SKILL.md) or [by hand](../docs/quickstart.md)
- [Frequently asked questions](faq.md)
- [Measured case studies](../docs/case-studies.md)
