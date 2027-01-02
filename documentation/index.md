---
title: CI-esta
description: Make GitHub Actions faster and cheaper. Run only the tests a change affects in Python, Rust and Bun, reuse jobs that already passed, and see what slows each run.
hide:
  - navigation
  - toc
---

<div class="lp ci" markdown="1">
<header><div><p class="brand">CI-esta</p><h1>Spend less time waiting for green.</h1><p>CI-esta makes GitHub Actions run only the work a change needs, in Python, Rust and Bun projects. Checks that already passed rest. Everything stays in your own workflows.</p><a class="cta" href="#try-it">Set up with one prompt ↓</a><p class="sub">Free · Apache 2.0 · Bring your own runners</p></div>
<aside><small>Browser CI on unchanged nights</small><strong>24×<span style="font-size:.32em;letter-spacing:-.03em"> faster</span></strong><p>Full checkpoints · 15–16 min</p><span class="bar"></span><p>Unchanged checks · 38–41 sec</p><span class="bar short" style="width:4.2%"></span><p>Three same-commit pairs. One-twelfth the estimated runner cost.</p><a href="adoption-case-studies/">See the runs and runner costs ↗</a></aside></header>
<section class="setup" id="try-it"><h2>Try it on your next PR.</h2><p>Open your repository in your coding agent and paste this prompt. Review the proposed workflow and its measurements in a pull request.</p><pre id="first-command">Set up CI-esta in this repository. Fetch https://ci-esta.readthedocs.io/en/latest/agent-setup.md and follow it.</pre><button type="button" hidden data-copy="first-command">Copy setup prompt</button><span role="status" aria-live="polite"></span><p><a href="docs/quickstart/">Set it up by hand →</a></p></section>
<section markdown="1">
<h2>Each push runs what it has to.</h2>

Suppose you change how checkout rounds a discount. CI follows that code to the pricing and checkout tests. The database lane, a group of checks that runs on its own, starts only if its tests depend on the change. On your next push, lanes that already passed with the same inputs rest.

```mermaid
flowchart LR
  accTitle: What CI-esta does with a push
  accDescr: A push is planned. Lanes the change cannot reach are skipped, lanes that already passed with the same inputs rest, and the rest run their affected tests. All three lead to one required check.
  push["Your push"] --> plan["Plan"]
  plan --> skip["<b>Skip</b><br/>change cannot reach it"]
  plan --> rest["<b>Rest</b><br/>same inputs already passed"]
  plan --> run["<b>Run</b><br/>affected tests only"]
  skip --> gate["One required check"]
  rest --> gate
  run --> gate
```

If the plan fails, every lane runs and the required check fails. A broken plan can never turn a pull request green. [How CI-esta works](how-it-works.md)

</section>
<section markdown="1">
<h2>Works with the tools you use.</h2>
<div class="grid" markdown="1">
<article markdown="1">
<h3>Python</h3>

Selects pytest files from your import graph, with [pytest-selective](https://github.com/gigaverse-app/pytest-selective). Caches uv environments and splits tests by recorded duration.

[Set up Python →](../docs/quickstart.md)
</article>
<article markdown="1">
<h3>Rust</h3>

Selects tests, `cargo check` and Clippy packages across a Cargo workspace, then runs them with `cargo-nextest`. Start with `ci-esta init cargo`.

[Set up Rust →](../docs/rust-test-selection.md)
</article>
<article markdown="1">
<h3>Bun and TypeScript</h3>

Selects `bun test` files from Bun's own import graph. Other runners, such as Vitest and Playwright, can skip and reuse whole lanes.

[Set up Bun →](../docs/bun-test-selection.md)
</article>
</div>
</section>
<section markdown="1">
<h2>Measured on GitHub Actions.</h2>
<div class="result" markdown="1">
<div markdown="1">

<!-- chart:python-selection -->
<picture><source media="(prefers-color-scheme: dark)" srcset="../docs/assets/charts/python-selection-dark.svg"><img alt="Python: run the tests the change can reach. Runner-seconds for two runs of the same commit. One MongoDB test (pytest-obligation): every test 1,602 s, affected tests 93 s; Package README (pytest-obligation): every test 1,691 s, affected tests 57 s; README (pytest-selective): every test 627 s, affected tests 48 s; One library test (due): every test 747 s, affected tests 388 s." src="../docs/assets/charts/python-selection-light.svg" width="720"></picture>
<!-- /chart -->

</div>
<div markdown="1">
<h3>Only what the edit reaches</h3>

Each pair runs the same commit twice, once with every test and once with only the affected ones.

[See the Python runs](../docs/benchmarks/2026-10-22.md)

</div>
</div>
<div class="result" markdown="1">
<div markdown="1">

<!-- chart:rust-ci -->
<picture><source media="(prefers-color-scheme: dark)" srcset="../docs/assets/charts/rust-ci-dark.svg"><img alt="Rust: CI time follows the size of the change. Runner-seconds per run, same workflow in each fork. oxc, 69 crates (full run: no cache): every job and test 513 s, one source file 273 s, documentation edit 54 s; git-cliff, 2 crates (full run: no cache for tests): every job and test 452 s, one source file 189 s, documentation edit 54 s; just, 3 packages (full run: warm cache): every job and test 136 s, documentation edit 52 s. Source-file runs restored a warm Rust cache, so caching explains part of their saving.." src="../docs/assets/charts/rust-ci-light.svg" width="720"></picture>
<!-- /chart -->

</div>
<div markdown="1">
<h3>No Rust job for a docs edit</h3>

Planning, the gate and the report are what remains. A source edit compiles and tests the crates it reaches.

[See the Rust runs and their cache state](../docs/rust-test-selection.md#measured-on-three-forks)

</div>
</div>
<div class="result" markdown="1">
<div markdown="1">

<!-- chart:lane-reuse -->
<picture><source media="(prefers-color-scheme: dark)" srcset="../docs/assets/charts/lane-reuse-dark.svg"><img alt="A check that already passed does not run again. Time to the validation gate. dry-lint, push to main (before and after adoption): checks run again 3m 48s, passing pr reused 49s; CI-esta PR #423, next push (same pull request): first run 3m 55s, passing lanes reused 1m 19s; CI-esta PR #432, after the merge (pull request, then main): pull request 4m 25s, passing pr reused 58s." src="../docs/assets/charts/lane-reuse-light.svg" width="720"></picture>
<!-- /chart -->

</div>
<div markdown="1">
<h3>Main trusts the pull request</h3>

The merged code already passed, so its lanes rest. The planner finds their receipts, and the gate still gives the verdict.

[See the reuse runs](../docs/case-studies.md)

</div>
</div>
<div class="result" markdown="1">
<div markdown="1">

<!-- chart:bun-selection -->
<picture><source media="(prefers-color-scheme: dark)" srcset="../docs/assets/charts/bun-selection-dark.svg"><img alt="Bun: 60% fewer test files, 6% less waiting. Percent of the run with all 829 files, mean of two runs each on one commit. Before, 829 files 100%, files run, 328 40%, runner time 81%, estimated cost 86%, time to green 94%." src="../docs/assets/charts/bun-selection-light.svg" width="720"></picture>
<!-- /chart -->

</div>
<div markdown="1">
<h3>Files are not minutes</h3>

Selection ran 40% of the files, but the check was only 6% sooner because it also waited for a build. Measure what your merge waits for.

[See the Bun runs](adoption-case-studies.md#when-file-selection-saves-more-runner-time-than-waiting-time)

</div>
</div>

These are individual runs, not averages. Your result depends on how often a change leaves work unaffected.

</section>
<section><h2>Where your CI time goes.</h2><div class="grid"><article><h3>Run affected tests</h3><p>Trace a change to the tests that exercise it, including indirect dependencies.</p></article><article><h3>Reuse passing checks</h3><p>Carry a successful result forward when the new push has matching inputs and scope.</p></article><article><h3>Hear about failures first</h3><p>Tests that failed on the last push run before anything else.</p></article><article><h3>Restore dependencies</h3><p>Reuse a matching environment and sync it with the lockfile.</p></article><article><h3>Balance slow tests</h3><p>Use timings from earlier runs to spread work across parallel workers.</p></article><article><h3>See what held up the merge</h3><p>Read the PR report for time to green, total runner time and the slowest job.</p></article></div></section>
<section markdown="1">
<h2>Before you adopt it.</h2>

- [Can CI-esta skip a test that would fail?](faq.md#can-ci-esta-skip-a-test-that-would-fail)
- [What happens when planning fails?](faq.md#what-happens-when-planning-fails)
- [How does it compare with Bazel, Turborepo and Nx?](faq.md#how-does-ci-esta-compare-with-bazel-turborepo-and-nx)
- [How much time will it save?](faq.md#how-much-time-will-ci-esta-save)

</section>
<footer markdown="1">
[GitHub](https://github.com/gigaverse-app/ci-esta) · [Case studies](../docs/case-studies.md) · [Adoption guide](../docs/tutorials/adoption-checklist.md) · [Actions reference](../docs/actions.md) · [FAQ](faq.md)
</footer>
</div>
