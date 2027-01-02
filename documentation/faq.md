---
title: "CI-esta FAQ: selective tests and job reuse in GitHub Actions"
description: How CI-esta decides what to skip, whether it can miss a failing test, what happens when planning fails, and how it compares with Bazel, Turborepo, Nx and paths-filter.
faq: true
---

# Frequently asked questions

## The basics

### What is CI-esta?

CI-esta is a free, open source set of GitHub Actions and a command-line tool that make CI faster and cheaper. It runs only the jobs and tests a change can affect, reuses jobs that already passed with the same inputs, and reports what each run cost in time. It works inside your existing workflows, on hosted or self-hosted runners.

### Does it work for Python, Rust and Bun?

Yes. Python projects select pytest files with [pytest-selective](https://github.com/gigaverse-app/pytest-selective). Rust workspaces select tests and packages with [`cargo-selective` and `cargo-nextest`](../docs/rust-test-selection.md). JavaScript and TypeScript projects that use `bun test` select files with [Bun's own import graph](../docs/bun-test-selection.md).

For Jest, Vitest, Go or any other runner, CI-esta can skip whole jobs, reuse passing jobs and report timings, but it does not choose individual tests. [Non-Python projects](../docs/non-python.md)

### How do I add it to my repository?

Paste this into your coding agent: "Set up CI-esta in this repository. Fetch https://ci-esta.readthedocs.io/en/latest/agent-setup.md and follow it." It opens a pull request for you to review. To do it by hand, follow the [quickstart](../docs/quickstart.md).

### Do I need an account, a server or different runners?

No. CI-esta runs inside GitHub Actions and has no hosted service to sign up for. It reads run data through the GitHub API with the workflow's own token.

## What gets skipped

### How does CI-esta decide what to skip?

It compares your commit with its base and follows each changed file through imports, packages, declared data files and the workflow's own scripts. A job that nothing in the change can reach is skipped. A job that is reached can still rest if the same job already passed with the same declared inputs. When CI-esta cannot tell, it runs the job. [How CI-esta works](how-it-works.md)

### Can CI-esta skip a test that would fail?

Yes, if the test depends on something CI-esta cannot see. Examples are a file the test reads at run time without a declaration, an external service, or a container tag that moved. CI-esta reduces this risk by running everything when it finds an uncertain dependency, and by letting you [replay a configuration against past failures](../docs/quickstart.md#diagnose-and-scaffold-in-one-command). You can also [run earlier failures again](#does-it-run-tests-that-failed-last-time). Keep a scheduled full run to catch what remains.

### What happens when planning fails?

The required check fails. Every lane also runs, so you still get test results, but the validation gate does not pass without a successful plan. This matters because GitHub counts a skipped job as a success, so a failed planner could otherwise turn a pull request green. [See the diagram](how-it-works.md#when-the-plan-fails-the-gate-fails)

### What is a completion receipt?

A receipt is a fingerprint of a job's inputs, recorded by the job's last step after the checks before it passed. A later run with the same fingerprint can rest that job, but only if the whole job succeeded on its first attempt. Receipts expire after 24 hours by default, and a newer failure of the same job can withdraw them. [Reuse passing jobs](../docs/evidence-reuse.md)

### Why is my required check stuck when a workflow is skipped?

GitHub leaves a required check pending if a `paths` or `branches` filter skips its whole workflow. Let the workflow start, skip jobs inside it, and require one final job that always reports a result. CI-esta's [`validation-gate`](../docs/selected-gates.md) is that job.

### Does it run tests that failed last time?

It can, if you add a step for it. `resolve-previous-failures` reads the JUnit reports of the branch's previous run and lists up to 100 failed test files by default. Pass that list to your test step to run those files first. Pass it to `plan-work` too, or a failing job that your push does not reach can still be skipped. The workflow from `ci-esta init cargo` passes the list to its test job only. [Re-run what failed first](../docs/failed-first.md)

## Results

### How much time will CI-esta save?

It depends on how often your changes leave jobs unaffected. In one browser workflow, runs with nothing relevant changed finished in 38 to 41 seconds instead of 15 to 16 minutes. A change that reaches the whole suite saves nothing, and planning adds time to every run: 14 to 38 seconds in the Rust runs we measured. [Case studies](../docs/case-studies.md)

### How do I find what makes my workflow slow?

Run `ci-esta doctor --root . --repository OWNER/REPO --since 14d`. It reads your past runs and ranks repeated work, slow steps and missing workflow settings. For a single run, this shows the chain of jobs that delayed the merge:

```bash
ci-esta report --repository OWNER/REPO --run-id RUN_ID --run-attempt 1 \
  --gate 'Validation gate' --critical-path
```

Replace the gate with the name of your required job. Both commands read GitHub with the token in `GH_TOKEN`. `report` writes its files to `ci-esta-report/` in the current folder, and neither command changes your repository on GitHub. [Measure the critical path](../docs/tutorials/measure-critical-path.md)

### Are runner minutes the same as my bill?

No. CI-esta reports runner-seconds, and can estimate cost from per-job minutes and a runner rate. Your plan, discounts and included minutes decide what you pay, and a value CI-esta cannot measure is shown as unavailable, never as zero.

## Compared with other tools

### How does CI-esta compare with Bazel, Turborepo and Nx?

Bazel, Turborepo and Nx organize how your project is built. CI-esta leaves your build commands alone and decides which GitHub Actions jobs and tests need to run. Choose a build system if you also want cached build outputs and faster local builds. Choose CI-esta if you want to keep pytest, Cargo or Bun as they are.

| | Works from | What is reused | What you set up |
| --- | --- | --- | --- |
| [Bazel](https://bazel.build/) | Build targets and their declared dependencies | Build outputs and test results | Build files for the whole project |
| [Turborepo](https://turborepo.com/) | JavaScript and TypeScript packages and their tasks | Task outputs and logs | A task file in a package workspace |
| [Nx](https://nx.dev/) | A project graph and its tasks | Task outputs and logs | Nx in the workspace, with plugins per language |
| CI-esta | Changed files, test imports and workflow jobs | The fact that a job passed | A planning job and a gate in your workflow |

They can work together: a CI-esta lane can run a Turborepo, Nx or Bazel command.

### How is it different from dorny/paths-filter?

[`dorny/paths-filter`](https://github.com/dorny/paths-filter) reports which path patterns a change matches, and you maintain the patterns. CI-esta follows dependencies, so a change in a shared module also selects tests in other folders that import it. It can also reuse earlier passes, and its gate checks that each skip was planned. For a repository with a few separate folders, a path filter may be enough.

### How is this different from caching dependencies?

A cache makes a job faster. CI-esta can avoid starting the job. They work well together, and CI-esta includes [validated environment caching](../docs/environment-cache.md) for Python. Restoring a cache never counts as proof that tests passed.

[More alternatives, including hosted services](../docs/alternatives.md)
