# Compute stage-scoped Docker cache key

Compute a sound, deterministic SHA-256 cache key scoped strictly to the transitive
Dockerfile stage closure of one or more `--target` stages, their referenced global
`ARG`s, and their `COPY`/`ADD` build-context inputs.

Editing an unrelated runtime stage or an unreferenced global `ARG` preserves the
exact cache key, avoiding needless rebuilds of expensive compiler, dependency, or
wheel-builder stages.

## Usage

```yaml
- name: Compute Docker builder cache key
  id: stage-key
  uses: gigaverse-app/ci-esta/actions/docker-stage-key@v1
  with:
    dockerfile: Dockerfile
    context: .
    targets: |
      toolchain
      wheel-builder
    extra-files: |
      scripts/build-wheels.sh
    prefix: docker-parts

- name: Restore cached build parts
  uses: actions/cache@v5
  with:
    path: /tmp/docker-parts
    key: ${{ steps.stage-key.outputs.key }}
```

## Recipe: base-stage-gated `cache-to` (avoid PR export overhead & `reuse-after-merge` starvation)

Exporting BuildKit `cache-to: type=gha,mode=max` on every PR adds 1–2 minutes of
upload overhead, while restricting `cache-to` to `push` on the default branch
starves the cache to 0% hits once `resolve-lane-evidence` runs with
`reuse-after-merge: 'true'` and skips post-merge jobs.

Hash your slow base stages (excluding app-file/build stages) with `docker-stage-key`
and probe a tiny weekly-scoped marker key with `lookup-only: true` so
`docker/build-push-action` exports `cache-to` **only** when base layers change or
the weekly epoch rolls over (avoiding both permanent eviction desync and redundant
`mode=max` uploads on every commit):

```yaml
- name: Compute base-stage cache key
  id: base-key
  uses: gigaverse-app/ci-esta/actions/docker-stage-key@v1
  with:
    dockerfile: Dockerfile
    context: .
    targets: |
      runtime-base
      runtime-on-base
      cli
    prefix: docker-base-warm

- name: Compute weekly cache epoch
  id: base-epoch
  run: printf 'week=%s\n' "$(date -u +%G-W%V)" >> "$GITHUB_OUTPUT"

- name: Probe base-stage warm marker
  id: base-warm
  uses: actions/cache/restore@v5
  with:
    path: /tmp/docker-base-warm
    key: ${{ steps.base-key.outputs.key }}-${{ steps.base-epoch.outputs.week }}
    lookup-only: true

- name: Build image
  uses: docker/build-push-action@v6
  with:
    context: .
    load: true
    provenance: false
    sbom: false
    cache-from: type=gha,scope=app-base
    cache-to: ${{ (steps.base-warm.outputs.cache-hit != 'true' || github.event_name == 'workflow_dispatch') && 'type=gha,mode=max,scope=app-base,ignore-error=true' || '' }}

- name: Create base-stage warm marker
  if: ${{ success() && steps.base-warm.outputs.cache-hit != 'true' }}
  run: mkdir -p /tmp/docker-base-warm && touch /tmp/docker-base-warm/marker

- name: Save base-stage warm marker
  if: ${{ success() && steps.base-warm.outputs.cache-hit != 'true' }}
  continue-on-error: true
  uses: actions/cache/save@v5
  with:
    path: /tmp/docker-base-warm
    key: ${{ steps.base-key.outputs.key }}-${{ steps.base-epoch.outputs.week }}
```

Because GitHub Actions caches are branch-scoped (PRs read their own branch cache
plus the default branch's cache), same-PR pushes hit `base-warm` immediately, and
cross-PR hits activate once a `workflow_dispatch` or weekly checkpoint run warms
the default branch. The weekly epoch suffix bounds any cache-eviction or transient
export desync to one week.

## Inputs

| Input | Default | Description |
| --- | --- | --- |
| `dockerfile` | `'Dockerfile'` | Path to the Dockerfile. |
| `context` | `'.'` | Path to the Docker build context directory. |
| `targets` | *(required)* | Newline- or comma-separated Dockerfile target stage names to include. |
| `extra-files` | `''` | Optional newline- or comma-separated extra build-context paths to include in the hash. |
| `prefix` | `''` | Optional prefix prepended to the `key` output (`<prefix>-<hash>`). |

## Outputs

| Output | Description |
| --- | --- |
| `hash` | 64-character lowercase hex SHA-256 digest of the transitive stage closure and inputs. |
| `key` | `<prefix>-<hash>` when `prefix` is non-empty, otherwise `<hash>`. |

## What is hashed

1. **Dockerfile parser directives** (`# syntax=...`, `# escape=...`, `# check=...`).
2. **Transitive stage closure** of `targets`, following `FROM`, `COPY --from=`,
   `ADD --from=`, and `RUN --mount=...,from=` (both named stages and numeric stage
   indices).
3. **Referenced global `ARG`s** used or redeclared in any included stage (transitively).
4. **Build-context inputs** from `COPY`/`ADD` (without `--from=`) in included stages
   and `extra-files`:
   - Regular files hash both their content and executable permission bits
     (`stat().st_mode & 0o111`).
   - Symlinks hash `("symlink", os.readlink(path))` without following them blindly,
     and fail loudly if a symlink escapes the build context.
   - Dockerfile heredoc bodies (`RUN <<EOF`, `COPY <<EOF`, `<<-EOF`, `<<"EOF"`) are
     preserved verbatim — comments (`#!/bin/sh`), blank lines, and trailing `\` inside
     heredocs are never stripped or joined.

## Fail-loud guarantees

Exits non-zero if `targets` is empty, a requested target stage does not exist, a
`COPY`/`ADD` or `extra-files` input is missing, a heredoc is unterminated, or any
path/symlink escapes the build context.
