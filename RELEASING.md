# Publishing CI-esta

The Python distribution is `ci-esta`; imports use `ci_esta`. Package versions
come from `pyproject.toml` and must match the GitHub release tag, such as `v1.0.0`.

PyPI Trusted Publishing uses owner `gigaverse-app`, repository `ci-esta`,
workflow `release.yml`, and GitHub environment `pypi`. No API token is needed.

1. Let Release Please open or update the release PR, which updates the version,
   changelog and the root package entry in `uv.lock`. Review it and require green CI.
2. Merge the release PR when ready to publish. After successful main CI,
   Release Please creates the version-matching tag and GitHub release.
3. The publish workflow validates the exact tag and version metadata, then runs
   the full Python test suites (both supported Python versions), runtime contracts,
   Quint contract replay, package metadata checks, and wheel/sdist installs once
   without diff planning or evidence reuse.
4. Only the tested artifacts are uploaded to PyPI with attestations. The
   publishing job has no checkout or build and alone receives OIDC permission.
5. Verify a clean install of the exact version and exercise `ci-esta --help`
   and `ci-esta-pytest pools` outside the source checkout.

After successful publication, the workflow advances `v1`, the explicitly declared
Actions API major in `release.yml`. It is independent of the Python package's
version. Consumers use `gigaverse-app/ci-esta/actions/NAME@v1`.
The maintainer explicitly approved removing the Bun JavaScript wrappers and
replacing `selection-module` with `python-path` within v1. Migrate the known
mobile consumer using [the Bun migration recipe](docs/bun-test-selection.md)
before advancing the alias. Immutable v1.6.2 and commit pins retain the old
interface for rollback. This Actions migration does not require Python 2.0.
Python consumers declare their own compatible package
range and keep exact artifacts in lockfiles.

Only canonical `actions/NAME` paths are supported by this Actions API. When
upgrading older callers, migrate `.github/actions/NAME` or top-level `NAME` to
`actions/NAME`. The initial namespace migration is deliberately included in the
1.x line. Incompatible Actions API changes normally require a new Actions
major unless the maintainer explicitly authorizes an in-place migration, as
with the Bun wrapper removal above. Python package version changes alone never
change that alias.

Full package release tags remain immutable. Prereleases do not advance the Actions
alias. Python package fixes require a new package release and successful
validation/publication. For an Actions-only change, advance `v1` to the merged
commit after its main CI and public action smoke pass. This does not require a
GitHub release, Python version change, or PyPI publication.

## Conventional Commits to PyPI

[Release Please](https://github.com/googleapis/release-please) owns version
calculation and the release PR, run by this checkout's
[`actions/release-please`](actions/release-please/README.md). `.github/workflows/release-please.yml` runs after
successful push CI on the current `main` head. Ordinary feature/fix merges update
the pending release PR; merging that PR is the publishing decision.

| Commit header | Version change |
| --- | --- |
| `fix:`, `perf:`, `revert:`, `docs:` | Patch, such as 0.1.2 to 0.1.3 |
| `feat:` | Minor, such as 0.1.2 to 0.2.0 |
| `feat!:`, `fix!:`, or a `BREAKING CHANGE:` footer | Minor below 1.0; major at 1.0 and later |
| `style:`, `refactor:`, `test:`, `build:`, `ci:`, `chore:` without breaking changes | No release on their own |

Squash with the checked PR title and retain breaking-change details in the body.
No automatic publishing happens just because an ordinary feature PR merges.

Documentation changes appear in the release's Documentation section. Before
merging the release PR, compare its body with the current version's CHANGELOG.md
section and the commits since the last release. Release Please owns the generated
notes; do not replace its refreshed body with a previously fetched copy when
editing the title or formatting. A stale body can omit changes from the eventual
GitHub release even when the release branch contains them.

```text
Conventional Commit -> successful main CI -> Release Please release PR
Maintainer merges release PR -> release-only CI (lint, version, build, wheel/sdist) -> tag + GitHub release
GitHub release -> Publish -> exact-tag full CI (both Pythons once) -> tested artifacts -> PyPI OIDC
```

The Python release strategy updates `pyproject.toml` and `CHANGELOG.md`; its
standard TOML extra-file updater changes only this project's version in
`uv.lock`. Dependency versions are not upgraded. The manifest starts at the
existing published version, and `bootstrap-sha` bounds the first release's
history to that release commit.

## Release automation setup and recovery

The `release-automation` environment permits only the `main` branch. Share the
existing organization `GV_CI_CROSS_REPO_TOKEN` secret with this repository;
the credential needs Contents and Pull requests write access. It creates release
PRs and GitHub releases so their events trigger the normal CI and Publish
workflows. Do not replace it with `GITHUB_TOKEN`, which suppresses those events.
The existing `pypi` environment remains restricted to `v*` tags.

PyPI authentication remains [Trusted Publishing](https://docs.pypi.org/trusted-publishers/using-a-publisher/):
no PyPI API token is stored. The publisher identity remains this repository's
`release.yml` workflow and `pypi` environment. Only its isolated upload job
receives `id-token: write`.

If release preparation fails, fix the cause and rerun the successful main CI run
to trigger Release Please again. If publication fails after a tag was created,
rerun the failed Publish run, or dispatch Publish on that exact `v<version>`
tag. It rechecks the tag/version match and full CI before uploading. Never move
an existing full release tag or reuse a published version for changed contents.
Prereleases remain a deliberate manual version/tag/release path; this automation
proposes normal SemVer releases.

To deliberately graduate to a major release, retain a `Release-As: 1.0.0`
footer in the merged commit body. Release Please prepares the version, lockfile
and changelog together; no permanent version override is needed in its config.

## Avoiding duplicate validation

Ordinary main pushes can reuse the merged PR's successful test, contract, Quint,
and public-action receipts when the complete declared inputs match. Strict
version-only Release Please PRs and release merges verify the exact same-repo
branch and diff before diff planning, avoiding redundant planning, application
regression suites, runtime contracts, and Quint contract replay while keeping
lint, import boundaries, version consistency, package build, metadata checks,
and wheel/source-distribution installation mandatory. Dependency, source, test,
workflow, fork, wrong-branch, or inconsistent version changes retain normal
validation; so do `test:full`, manual reruns, schedules, and explicit full
checkpoints.

The Publish workflow validates the exact tag and version metadata and executes
the full validation suite once across both supported Python versions before
uploading its tested distributions. See the opt-in contracts in
[the evidence reuse guide](docs/evidence-reuse.md).
