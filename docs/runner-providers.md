# Choose a runner provider

This page helps you choose between staying on GitHub's runners, Jog and Namespace.
Prices and provider facts were checked on 2026-12-29 and change over time. CI-esta
estimates costs; it never changes where jobs run.

## Stay on GitHub when

- GitHub's minutes cost you nothing. Standard runners are free on public repositories, and a
  private repository has [included minutes](https://docs.github.com/en/billing/reference/actions-runner-pricing)
  that other providers' bills do not use.
- The job deploys, publishes or signs, or runs pull requests from forks.

## Which one to pick

- **Jog** when the lowest price matters most and the job runs on Linux x64. It
  [bills by the second](https://usejog.com/docs/costs/), so short jobs cost least.
- **Namespace** when speed matters most, when the job needs arm64 or Windows, or when the
  provider must show a security audit. It was the fastest of the four in the [benchmark below](#one-public-benchmark).

Any other provider can be priced by hand with [`runner-sku-rates-json`](github-actions-observability.md#explicit-runner-rates).

## At a glance

| | Jog | Namespace |
| --- | --- | --- |
| Machines | [Linux x64](https://usejog.com/docs/pricing/) | [Linux x64 and arm64, Windows, macOS](https://namespace.so/docs/reference/github-actions/runner-configuration) |
| Billing | [By the second](https://usejog.com/docs/costs/) | [By the minute, at least one; a remainder of 15 seconds or less is dropped](https://namespace.so/docs/architecture/compute/machine-shapes) |
| 4 vCPU Linux x64, per minute | [16 GB: $0.0024](https://usejog.com/docs/pricing/) | [8 GB: $0.006; 16 GB: $0.012](https://namespace.so/pricing) |
| Accounts and credit | [Personal and organization; new organizations may wait on a list. Prepaid from $5 / $20](https://usejog.com/docs/pricing/) | [Pay as you go, or prepaid monthly plans of $100 and $250](https://namespace.so/pricing) |
| Company and security | [Founded 2026, team of 2](https://www.ycombinator.com/companies/jog); its docs do not describe a security certification | [SOC 2 Type II badge](https://namespace.so/docs/concepts/auditlog) |

## One public benchmark

[RunnersBench](https://runnersbench.com/), results of 2026-12-28: the same CI work on 4 vCPU
Linux x64, median of three runs.

| Runner | Total time | List cost |
| --- | ---: | ---: |
| GitHub | 466 s | $0.12 |
| Jog | 279 s | $0.0112 |
| Jog Max | 256 s | $0.0206 |
| Namespace | 216 s | $0.0200 |

These are the site's costs, not CI-esta estimates. The Namespace machine was `4x8`, with 8 GB of
memory against 16 GB for the others; its 16 GB shape costs twice as much per minute. This is one
workload, so test your own job and [measure the impact](measured-impact.md).

## Before moving a job

The provider's app gets access to the repository, and the job's code and secrets run on its
machines. Keep jobs that deploy, publish or sign, and pull requests from forks, on GitHub.

## How CI-esta prices them

Set `runner-pricing-plugins: jog` or `runner-pricing-plugins: namespace`; `auto` also checks the runner name.
See [Jog runners](jog.md) and [runner pricing plugins](github-actions-observability.md#optional-runner-pricing-plugins).

For Namespace, CI-esta uses the $0.0015 per-unit overage rate. The [pricing page](https://namespace.so/pricing)
does not say that the $0 plan pays this rate. CI-esta uses it because it is the higher one: prepaid plans work
out at $0.001. Namespace's macOS machines are unpriced because the page's macOS price does not match its own
formula. Profile labels are unpriced because they do not state the machine size.
