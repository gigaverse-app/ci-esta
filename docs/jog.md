# Using CI-esta with Jog runners

Set `runner-pricing-plugins: auto` on the report action or reusable workflow to price
[Jog and Jog Max](https://usejog.com/docs/pricing/) when GitHub records a single
recognized label and a runner name beginning with `jog-`. A name is a hint, not
proof of ownership. Use `runner-pricing-plugins: jog` for exact labels without the
name check. The action defaults to an empty plugin list. The report and queue
CLIs default to `auto` and accept `--runner-pricing-plugins ''` to disable plugins.

The catalog includes both 2-vCPU aliases and sizes up to 32 vCPUs. Each
attempt is [rounded up to a microdollar](https://usejog.com/docs/costs/) before
summing. Explicit label mappings win and keep their per-minute rules. Unknown
or ambiguous timed jobs withhold the total. See [runner pricing](github-actions-observability.md)
for mixed runs, overrides and adding another provider. Reporting never changes
where jobs run. To compare Jog with GitHub and Namespace, see
[Choose a runner provider](runner-providers.md).

## Host telemetry and right-sizing via Jog's API

Pass a read-only Jog personal access token (`advice` scope) as the optional `jog-token` input on `actions/ci-observability@v1` (or `secrets.JOG_TOKEN` on `.github/workflows/report.yml`, or `JOG_TOKEN` / `~/.config/jog/advice-ORG.header` in the CLI):

```yaml
jobs:
  report:
    uses: gigaverse-app/ci-esta/.github/workflows/report.yml@v1
    with:
      runner-pricing-plugins: auto
      run-id: ${{ github.event.workflow_run.id }}
      run-attempt: ${{ github.event.workflow_run.run_attempt }}
      head-sha: ${{ github.event.workflow_run.head_sha }}
    secrets:
      JOG_TOKEN: ${{ secrets.JOG_TOKEN }}
```

The enabled plugin uses the [Jog API](https://usejog.com/docs/api/) only when
a token is available. The reusable workflow passes the optional secret directly
to the reporter. Keep it out of jobs executing untrusted code. The provider
stores measurements (including native interval samples and per-step peaks) in
`extensions["ci-esta.runner-providers"]["jog"]` so `ci-esta render` and generic
evidence readers can replay them offline. Collection starts with one bounded
repository list request, then fetches per-job resource samples for up to 24
prioritized jobs across four workers within a 12-second budget, tripping a
circuit breaker on auth, rate-limit, or repeated transport errors. Missing
observations retain estimates and log fallbacks.


- **Authoritative charges and resource telemetry (`GET /api/orgs/{org}/advice/runs?jobId=...`, route version 5):**
  - Replaces catalog estimates with Jog's authoritative billed seconds and micro-dollar charge (before free minutes and credits).
  - Populates `RunnerCpuAllocation` (`used_core_seconds`, `unused_core_seconds`, `peak_sampled_cores`) from Jog's resource samples without needing Prometheus or log scraping.
  - Reports peak memory (excluding file cache) vs runner RAM limit, OOM kernel kills, peak disk usage, disk I/O read/write, I/O wait stalls, network RX/TX, and per-step CPU/memory/I/O hotspots.
  - Emits bounded Prometheus gauges keyed by `pool`: `ci_jog_billed_cost_usd`, `ci_runner_memory_peak_bytes`, `ci_runner_memory_kills_total`, `ci_runner_disk_peak_bytes`, `ci_runner_io_read_bytes`, `ci_runner_io_write_bytes`, `ci_runner_io_stall_seconds`, `ci_runner_network_rx_bytes`, and `ci_runner_network_tx_bytes`.
- **30-day right-sizing advice (`GET /api/orgs/{org}/advice?repo=...`, route version 4):**
  - Surfaces actionable size recommendations (`failing`, `more-memory`, `go-back`, `smaller`, `larger`) for jobs observed in the run.
- **Fail-open:** If Jog has not settled a job yet (`404`) or the API is rate-limited/unavailable, CI-esta falls back cleanly to log counters (`measure-runner-cpu`) and per-second catalog pricing without failing the report.

### CLI commands

```bash
# Inspect 30-day right-sizing advice for a repository
ci-esta jog advice --repository OWNER/REPO [--goal cost|balanced|speed] [--json]

# Check organization balance, free minutes remaining, and daily spend (requires billing scope)
ci-esta jog balance --org ORG [--days 7] [--tz UTC] [--json]

# Report a completed run with automatic Jog pricing + Jog API telemetry (reads JOG_TOKEN or ~/.config/jog/)
ci-esta report --repository OWNER/REPO --run-id RUN_ID --gate 'GATE' --critical-path
```

## CPU measurement without a Jog token

`gigaverse-app/ci-esta/actions/measure-runner-cpu@v1` supports both GitHub-hosted Linux VMs and Jog dedicated Linux VMs (`startsWith(runner.name, 'jog-')`). When `JOG_TOKEN` is not configured, CI-esta reads `[ci-esta-job-cpu]` counters from the completed job log and computes used vs unused core-seconds automatically.

## Caching optimizations on Jog

Both setup actions default to `cache-backend: auto`. When archive caching is
enabled, runners named `jog-*` use [Jog's native cache](https://github.com/usejog/cache/releases/tag/v1.0.1).
Other runners use `actions/cache`. Set `cache-backend: actions` to keep using
stock archives on Jog or `cache-backend: jog` to force the native backend.

Jog's native cache stores archives separately from `actions/cache`. Expect a
cold restore until an eligible job saves the new entry. For uv, a default-branch
run normally does this. New native archives use `jog-compression: zstd`.
Choose `zstd-fast` or `none` to override it. Existing entries keep their
original compression. Sharing stays scoped to the branch by default.

For Bun, a native cold restore can appear as `unavailable`. Jog returns the
same `cache-hit: false`, empty matched key and `cache-source: none` for a miss,
a disabled cache or a transport failure. Check the restore step log to tell
them apart.

- **`setup-cached-uv@v1`:**
  - Restores `.venv` **before** calling `astral-sh/setup-uv`, so an exact `.venv` hit skips restoring and uploading `uv`'s separate download cache (`enable-cache: false`) while still running `uv sync --locked`.
  - Limits `setup-uv` download cache uploads to default-branch runs so PRs do not upload branch-scoped archives.
  - Reports the cache tier (`host`, `peer`, `r2`), compressed size, and matched scope for native hits.
  - Opt into cross-PR `.venv` sharing with `jog-share: pr` (and protected-branch promotion with `jog-promote: exact` when enabled on `usejog.com`).
- **`setup-cached-bun@v1`:**
  - `cache-downloads: 'true'` keeps download archives enabled by default, including native tier and size reporting on Jog. Keep it for private registries and custom proxies.
  - Set `cache-downloads: auto` to skip the archive on Jog when automatic package caching covers your public dependencies. Frozen installation and measurements still run.
- **`report-cache@v1`:**
  - Accepts optional `cache-source`, `cache-size-bytes`, and `cache-matched-scope` inputs from `usejog/cache/restore@v1.0.1` so custom build caches show their NVMe/peer/R2 hit tier and size in the PR report.

## Static workflow checks and benchmarking

- **`ci-esta adoption`** inspects Jog workflows for common pitfalls:
  - `jog-single-label`: mixing a Jog label with extra `runs-on` labels (such as `[self-hosted, jog]`).
  - `jog-docker-gha-cache`: redundant `cache-from`/`cache-to: type=gha` on default Docker/Buildx builders.
  - `jog-docker-container-driver`: unnecessary `driver: docker-container` for single-platform Linux x64 builds.
  - `jog-redundant-package-cache`: manual `actions/cache` steps archiving only global package directories already cached automatically by Jog.
- **Cost benchmarks:** `ImpactComparison` supports `metric: "cost"` to compare estimated USD cost across same-head runs (for example, `8vcpu-runner` vs `jog-8vcpu`), and `ci-esta queue` includes per-pool `cost_usd` summaries (`median_usd`, `p95_usd`, `total_usd`) alongside queue, cache, and work timings.
