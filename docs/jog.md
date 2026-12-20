# Using CI-esta with Jog runners

CI-esta supports [Jog](https://usejog.com) and Jog Max runners out of the box across pricing, host telemetry, CPU measurement, caching, workflow audits, and benchmarking.

## Automatic per-second pricing and capacity

Every official Jog and Jog Max label is built into CI-esta's runner catalog (`jog`, `jog-2vcpu`, `jog-4vcpu`, `jog-8vcpu`, `jog-16vcpu`, `jog-32vcpu`, and the matching `jog-max*` sizes, verified 2026-12-20 against [Jog pricing](https://usejog.com/docs/pricing/)).

- **Zero-config detection (`jog-pricing: auto`, default):** When a job has one official Jog label and GitHub reports a `jog-*` runner name, CI-esta automatically prices it by the second (rounding each job up to one microdollar before summing, matching [Jog's cost model](https://usejog.com/docs/costs/)), records `0s` rounding waste, and attributes its exact vCPU reservation (`2` to `32` cores) and RAM capacity (`4 GiB` per vCPU).
- **Explicit override:** Pass `jog-pricing: 'true'` to price official Jog labels even in synthetic/offline snapshots without a `jog-*` runner name, or `jog-pricing: 'false'` to disable built-in Jog catalog pricing. Explicit entries in `runner-sku-rates-json` always take precedence.
- **Public repositories:** Unlike GitHub's standard Linux runners, Jog charges the same per-second list prices in public and private repositories. CI-esta reflects this automatically.
- **Mixed runs:** Workflows that combine GitHub-hosted and Jog jobs price each job under its own billing rule in the same report.

## Host telemetry and right-sizing via Jog's API

Pass a read-only Jog personal access token (`advice` scope) as the optional `jog-token` input on `actions/ci-observability@v1` (or `secrets.JOG_TOKEN` on `.github/workflows/report.yml`, or `JOG_TOKEN` / `~/.config/jog/advice-ORG.header` in the CLI):

```yaml
jobs:
  report:
    uses: gigaverse-app/ci-esta/.github/workflows/report.yml@v1
    with:
      run-id: ${{ github.event.workflow_run.id }}
      run-attempt: ${{ github.event.workflow_run.run_attempt }}
      head-sha: ${{ github.event.workflow_run.head_sha }}
    secrets:
      JOG_TOKEN: ${{ secrets.JOG_TOKEN }}
```

When `JOG_TOKEN` is present, CI-esta enriches completed Jog jobs from `https://usejog.com/api`:

- **Authoritative charges and resource telemetry (`GET /api/orgs/{org}/advice/runs?jobId=...`, route version 5):**
  - Replaces catalog estimates with Jog's authoritative billed seconds and micro-dollar charge (before free minutes and credits).
  - Populates `RunnerCpuAllocation` (`used_core_seconds`, `unused_core_seconds`, `peak_sampled_cores`) directly from Jog's hypervisor samples without needing Prometheus or log scraping.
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

Jog provides 100 GB of free organization cache, automatic transparent caching for Docker BuildKit layers and public package downloads (npm/pnpm/yarn/bun, PyPI `pip`, Cargo, Hex, `apt`, `apk`), and `usejog/cache@v1` with 3-tier NVMe/peer/R2 storage and controlled PR sharing.

- **`setup-cached-uv@v1`:**
  - Restores `.venv` **before** calling `astral-sh/setup-uv`, so an exact `.venv` hit skips restoring and uploading `uv`'s separate download cache (`enable-cache: false`) while still running `uv sync --locked`.
  - Limits `setup-uv` download cache uploads to default-branch runs so PRs do not upload branch-scoped archives.
  - Uses `usejog/cache/restore@v1` and `usejog/cache/save@v1` automatically on Jog runners (`cache-backend: auto`), defaulting to `zstd-fast` compression and recording cache tier (`host`, `peer`, `r2`), compressed size, and matched scope in the observability report.
  - Opt into cross-PR `.venv` sharing with `jog-share: pr` (and protected-branch promotion with `jog-promote: exact` when enabled on `usejog.com`).
- **`setup-cached-bun@v1`:**
  - Set `cache-downloads: auto` to skip redundant manual Bun download archives on Jog (where Jog accelerates public npm/Bun downloads automatically) while retaining frozen `bun install` and measurements, or keep `cache-downloads: true` with `usejog/cache@v1` tier/size reporting.
- **`report-cache@v1`:**
  - Accepts optional `cache-source`, `cache-size-bytes`, and `cache-matched-scope` inputs from `usejog/cache/restore@v1` so custom build caches show their NVMe/peer/R2 hit tier and size in the PR report.

## Static workflow checks and benchmarking

- **`ci-esta adoption`** inspects Jog workflows for common pitfalls:
  - `jog-single-label`: mixing a Jog label with extra `runs-on` labels (such as `[self-hosted, jog]`).
  - `jog-docker-gha-cache`: redundant `cache-from`/`cache-to: type=gha` on default Docker/Buildx builders.
  - `jog-docker-container-driver`: unnecessary `driver: docker-container` for single-platform Linux x64 builds.
  - `jog-redundant-package-cache`: manual `actions/cache` steps archiving only global package directories already cached automatically by Jog.
- **Cost benchmarks:** `ImpactComparison` supports `metric: "cost"` to compare estimated USD cost across same-head runs (for example, `8vcpu-runner` vs `jog-8vcpu`), and `ci-esta queue` includes per-pool `cost_usd` summaries (`median_usd`, `p95_usd`, `total_usd`) alongside queue, cache, and work timings.
