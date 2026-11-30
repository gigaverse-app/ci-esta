# Measured dependency, build and tool caches

## Bun dependency downloads

`setup-cached-bun` installs the version in `.bun-version`, restores Bun's package
download cache, and always runs `bun install --frozen-lockfile`. Configure private
registry credentials and SSH in the caller before invoking it. It uses the cache
directory returned by `bun pm cache`, including `BUN_INSTALL_CACHE_DIR` overrides.

```yaml
- uses: actions/checkout@v7
- uses: gigaverse-app/ci-esta/actions/setup-cached-bun@v1
- run: bun test
```

The key includes OS, architecture, resolved Bun version, patch files, lockfiles
and package manifests. `node_modules` is excluded from manifest hashing. Older
keys with the same platform, runtime, patches and optional `cache-salt` can supply
downloads; the locked install remains mandatory. Successful installation saves
new download entries immediately, even if a later test fails. Cache service
failures fall back to installation; failed installation still fails the job.

Each setup publishes a `ci-esta/cache-operation/v1` artifact with the source
run/attempt/head, exact or fallback hit, miss, skipped or unavailable outcome,
restore/save elapsed times and locked-install result/time. These are package
downloads, not a validated complete environment or evidence of passing tests.
The separate cache of the Bun executable maintained by `setup-bun` is outside
these dependency-cache measurements. Timings bracket action boundaries and include
small step-transition overhead. A skipped save remains unavailable, not zero.

Use `working-directory` for another lockfile location and `bun-version-file` for
another version file. Multiple calls in one job need distinct `measurement-name`
values. Matrix jobs should set `job-name` to their exact displayed Actions name.
`cache-salt` provides an isolated namespace for cold/warm experiments.
Set `cache-downloads: 'false'` when fresh downloads beat archive transfer and
extraction, or when a runner already supplies a persistent package cache. The
locked install and its measurements still run; restore/save are reported as
skipped. This switch does not delete a runner's existing local cache.

Download caching is the portable default. Expanded `node_modules` trees can be
larger, contain native build output, and depend on lifecycle scripts and the
runner's system libraries. Measure both paths before adding an installed-tree
cache through `report-cache`; include mandatory installation and archive costs.
For custom installation flags or cache policies, compose `setup-bun`, your own
locked installation and `report-cache` instead of weakening the shared action's
frozen-install contract.

The [web benchmark](benchmarks/2026-10-24-bun-cache.md) compares all four paths,
including cache overhead. For that consumer, fresh installation was competitive
with restoring its large archives, so it disables dependency archive caching
while retaining the smaller compiler and tool caches.

## Other download, build and tool caches

For caches outside dependency setup, keep the caller's validation and save policy
and publish the native restore outputs with `report-cache`:

```yaml
- name: Restore compiler state
  id: compiler
  uses: actions/cache/restore@v5
  with:
    path: build
    key: compiler-${{ runner.os }}-${{ github.sha }}
    restore-keys: compiler-${{ runner.os }}-
- run: bun run typecheck
- name: Save compiler state
  if: ${{ success() && steps.compiler.outputs.cache-hit != 'true' }}
  uses: actions/cache/save@v5
  with:
    path: build
    key: ${{ steps.compiler.outputs.cache-primary-key }}
- uses: gigaverse-app/ci-esta/actions/report-cache@v1
  if: always()
  continue-on-error: true
  with:
    name: Compiler state
    kind: build
    restore-outcome: ${{ steps.compiler.outcome }}
    cache-hit: ${{ steps.compiler.outputs.cache-hit }}
    primary-key: ${{ steps.compiler.outputs.cache-primary-key }}
    matched-key: ${{ steps.compiler.outputs.cache-matched-key }}
    restore-step: Restore compiler state
    save-step: Save compiler state
```

Use `kind: download`, `build` or `tool`. A fallback hit requires a matched key;
`cache-hit: false` alone cannot establish one. The observer matches exact job
and step names in the same run attempt to obtain restore/save timings, including
saves after publication. Missing, ambiguous and skipped steps stay unmeasured.
Cache keys are consumed to classify the restore but are not retained in reports.

Reporting failures do not gate validation. Cache overhead is already included in
job time. Hits do not establish time saved; that requires a comparable cold run.

Tool caches can restore successfully while their launcher reinstalls anyway.
For example, Bun 1.4.2 expires even exact-version `bunx` installations after one
day. An immutable GitHub archive can therefore restore an already expired tool
on every run. Measure the command after restoration and test an aged archive,
not only a cache created minutes earlier. Keep pinned-version validation and a
working cold-install path when adapting a tool's freshness policy.

## Python environments

The `setup-cached-uv` composite extracts the useful environment-restore pattern
from Backend and AI without their private authentication or service policy.
It restores an exact `.venv`, repairs unusable restores and **always runs
`uv sync --locked`**. Cache contents accelerate installation; they never prove
that dependencies or tests are valid.

```yaml
- uses: actions/checkout@v7
- uses: gigaverse-app/ci-esta/actions/setup-cached-uv@v1
  with:
    python-version: '3.14'
    sync-args: --all-packages --only-group lint
- run: uv run --no-sync ruff check .
```

Use `working-directory` for another workspace and `cache-variant` for additional
system-library or container ABI inputs. The identity includes resolved Python
version/executable, OS, architecture, absolute workspace path, all discovered
uv locks/Python manifests, group/extra/install flags and the helper's own version.
Different dependency groups cannot share an exact environment accidentally.
There are no broad restore prefixes. Cache errors fall back to installation.

Successful default-branch push, schedule and manual-dispatch setup can save the shared environment cache.
PRs can restore it but cannot save into the shared default-branch scope. Package
download caching remains enabled. Private dependency authentication belongs in
the caller process; never cache credentials or token files inside `.venv`.

Supported sync flags cover groups, extras, packages and workspace installation.
The action deliberately rejects unlocked installs, alternate Python/project flags
and `--no-editable`: cached non-editable local source would require a separate
source-content identity. It validates the restored interpreter and prefix before
synchronization. A broken environment is removed within the workspace and rebuilt;
a `.venv` symlink is unlinked without deleting its external target.

On self-hosted runners whose workspace is a separate volume from the home
directory, such as Actions Runner Controller pods, set
`uv-cache-path: ${{ runner.temp }}/setup-uv-cache`. `setup-uv` otherwise keeps
its cache in the home directory there, uv cannot hard-link across filesystems,
and every package is written twice. This is the location `setup-uv` already
uses on GitHub-hosted runners, so the input changes nothing there. Leave it
empty on persistent self-hosted runners that rely on a cache surviving between
jobs. The [2026-11-17 measurement](benchmarks/2026-11-17-self-hosted-disk.md)
recorded 40 seconds less setup overhead per job with this and an earlier
service start.

## Runners that keep packages between jobs

A self-hosted runner can keep one folder of downloaded packages for all its jobs,
for example a directory of the node mounted into every runner pod. It announces
the folder in `RUNNER_PACKAGES_DIR`. `setup-cached-uv` then uses
`$RUNNER_PACKAGES_DIR/uv` as uv's download cache and `setup-cached-bun` uses
`$RUNNER_PACKAGES_DIR/bun` as Bun's, for the install and for the rest of the job.
Nothing is restored before such a job or uploaded after it.

A job that finds no folder yet installs exactly as it would on any runner, and
then publishes a copy of its download cache as the folder, in the background,
for the jobs that follow. The copy is built beside the folder and renamed into
place, so no job sees part of it, and an existing folder is never replaced. The
first job must not download straight into an empty folder: cloning files that
were just written waits for them to reach the disk, which took 18 s for a 1.9 GB
environment on 30 November 2026, against 0.1 s for the usual hard link.

The `.venv` archive is skipped too, whatever `cache-environment` says: with the
packages local, uv recreates the environment by cloning files, which is faster
than downloading an archive of it. uv is told to clone (`UV_LINK_MODE=clone`)
unless the job already chose a link mode, because its default hard link fails
across mounts and falls back to copying every file: 19 s for a 1.9 GB
environment, against 0.2 s cloned.

The runner keeps ready environments the same way. After its locked sync a job
publishes its `.venv` as `$RUNNER_PACKAGES_DIR/venv-<identity>`, where the
identity is the one the `.venv` archive uses (lock, interpreter, sync flags,
checkout path), with `-compiled` appended when the job compiled bytecode. A
later job with the same identity starts from a clone of it, and the locked sync
verifies it as always. uv is not asked to compile such an environment again:
its bytecode arrived with it, and uv would still visit every module. Measured
on 30 November 2026 for a 2.4 GB environment of 30,626 modules: the copy took
2.1 s and the whole setup step 6 s, against 11 to 15 s when uv installed and
compiled it. A changed lock has a new identity, so that job installs from the
package folder and publishes the new environment. Half the runner's disk stays
free for the jobs: before a publish, the environments used longest ago are
removed until it is, and if that is not enough nothing is published. The
downloaded packages are kept, since every environment shares them. Each publish writes its result to
`$RUNNER_TEMP/runner-packages-*.log`.

The folder replaces `uv-cache-path` and GitHub's cache for downloads. This is
required, not an optimization: `setup-uv` saves its cache after
`uv cache prune --ci`, which deletes every prebuilt wheel, and that would empty
the folder for every later job. Hosted runners set no such variable and behave
as before. Pass `runner-packages: 'false'` to ignore the folder. Every job on
the runner can write to it, so use this only where the runner serves
repositories that trust each other.

Put the folder on the same filesystem as the job's workspace. Hard links fail
across two mounts, but uv and Bun then clone or copy; on a reflink filesystem
such as XFS that is as fast as a link. Measured on 30 November 2026 on such a
runner: installing numpy, pandas and scipy took 2.7 s cold and 0.04 s from the
folder.

When the job starts several Python processes right after setup, such as local
test shards, set `compile-bytecode: 'true'` and list your own source
directories in `compile-paths` (for example `src tests`). uv installs without
bytecode, so otherwise every shard compiles the modules it imports for itself,
all at the same time. Sixteen cold shards finished collecting in a median of
26 s with bytecode in place and 43 s without, for about 3 s of extra setup
([2026-11-17 measurement](benchmarks/2026-11-17-shard-bytecode.md)). A job that
starts one process gains little. A file in `compile-paths` that does not compile
is skipped; the test that imports it reports the error.

## Measure before claiming a saving

Compare a cold default-branch push and a subsequent warm run with the same
interpreter, lock, group flags, runner image and workload. `cache-hit` records
the exact restore result. Keep restore, synchronization and save timings in the
CI-esta report; decompression can cost more than installation for tiny projects.
Use `cache-salt` for an isolated experiment, not a per-run production key.
Record job/run/attempt/head identities and include the cold cache save overhead.
Do not attribute test-selection savings to this cache.
