# Verify Python release lock offline

Provision an explicit Python interpreter and `uv` without package caches or
dependency installation, then verify `pyproject.toml` and `uv.lock` offline.

Use this action after [`release-scope`](../release-scope/action.yml) when a
strict Python Release Please PR needs offline lockfile proof before bypassing
full test installation. `release-scope` already proves version agreement across
`pyproject.toml`, `uv.lock`, and `.release-please-manifest.json`; this action
does not duplicate release classification.

## Why Python is activated before `setup-uv`

`astral-sh/setup-uv` with `python-version` exports `UV_PYTHON` but does not
activate preinstalled interpreters from the runner toolcache onto `PATH`. In
offline mode (`uv lock --locked --offline`), `uv` refuses to download a managed
Python and fails with `No interpreter found for Python <version>` unless that
interpreter is already on `PATH`. Activating `actions/setup-python@v6.3.0` first
puts the explicit interpreter on `PATH` before `setup-uv` runs, keeping package
caching disabled (`enable-cache: false` and `--no-cache`) and installing zero
project dependencies.

## Usage

```yaml
# Requires only contents: read (via actions/checkout).
- uses: gigaverse-app/ci-esta/actions/verify-release-lock@v1
  with:
    python-version: '3.14'
    uv-version: '0.11.19' # optional; omit to reuse caller uv or project config
    release-please-config: release-please-config.json # optional root package-name check
```

## Inputs

| Input | Required | Default | Description |
| --- | --- | --- | --- |
| `python-version` | Yes | — | Explicit Python version activated by `actions/setup-python@v6.3.0` and passed to `uv lock --locked --offline --no-cache --python`. |
| `uv-version` | No | `''` | Exact `uv` version to require. When set, reuses a preinstalled `uv` on `PATH` only on an exact version match and otherwise installs the pinned version with `astral-sh/setup-uv@v10.4.2`. When empty, reuses any working `uv` on `PATH` or lets `setup-uv` resolve from project configuration. |
| `working-directory` | No | `.` | Project root containing `pyproject.toml` and `uv.lock`, relative to the workspace. |
| `release-please-config` | No | `''` | Optional path relative to `working-directory` (for example, `release-please-config.json`). When supplied, verifies that `packages["."]["package-name"]` matches `pyproject.toml` `[project].name` after PEP 503 normalization. |

## Permissions, guarantees, and limits

- **Permissions:** No GitHub API calls or tokens beyond what `actions/checkout`
  already used (`contents: read`).
- **No package installation or cache mutation:** Runs `astral-sh/setup-uv@v10.4.2`
  with `enable-cache: false` and executes `uv lock --locked --offline --no-cache`.
  Fails if `uv.lock` changes or `.venv` is created.
- **Trust boundary:** Passing `verify-release-lock` proves that `uv` accepts
  `pyproject.toml` + `uv.lock` offline for `python-version` (and, when supplied,
  that `release-please-config.json` names the same root package). It does not
  classify a PR diff, prove base-branch CI freshness, or replace wheel/sdist
  build and import checks for published libraries.
