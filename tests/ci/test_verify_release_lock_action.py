"""Invariant and real-uv offline verification tests for actions/verify-release-lock."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
ACTION_DIR = ROOT / "actions" / "verify-release-lock"
ACTION_FILE = ACTION_DIR / "action.yml"
VERIFY_SCRIPT = ACTION_DIR / "verify.py"
README_FILE = ACTION_DIR / "README.md"
CATALOG_FILE = ROOT / "actions" / "README.md"

CURRENT_PYTHON_MINOR = f"{sys.version_info.major}.{sys.version_info.minor}"
STANDALONE_PYTHON_DIR = (
    Path(sys.executable).resolve().parent if os.name == "posix" else Path(sys.base_prefix)
)


def _load_verify_module():
    spec = importlib.util.spec_from_file_location("_test_verify_release_lock", VERIFY_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_action() -> dict:
    return yaml.safe_load(ACTION_FILE.read_text(encoding="utf-8"))


def _stage_minimal_locked_project(
    project_dir: Path,
    *,
    uv_executable: str,
    package_name: str = "example-pkg",
    version: str = "1.2.0",
    python_minor: str = CURRENT_PYTHON_MINOR,
) -> Path:
    project_dir.mkdir(parents=True, exist_ok=True)
    pyproject = (
        f"[project]\n"
        f'name = "{package_name}"\n'
        f'version = "{version}"\n'
        f'requires-python = ">={python_minor}"\n'
        f"dependencies = []\n"
    )
    (project_dir / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    subprocess.run(
        [uv_executable, "lock", "--python", python_minor],
        cwd=project_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    return project_dir


def _stage_real_repo_lock_bump(project_dir: Path, *, bump_to: str = "1.99.0") -> Path:
    """Copy the real ci-esta pyproject.toml + uv.lock and apply a version-only bump."""
    project_dir.mkdir(parents=True, exist_ok=True)
    pyproject_text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    lock_text = (ROOT / "uv.lock").read_text(encoding="utf-8")
    (project_dir / "README.md").write_text((ROOT / "README.md").read_text(encoding="utf-8"), encoding="utf-8")

    match = re.search(r'(?m)^version = "([0-9]+\.[0-9]+\.[0-9]+)"$', pyproject_text)
    assert match is not None
    current_version = match.group(1)
    assert current_version != bump_to

    bumped_pyproject = pyproject_text.replace(f'version = "{current_version}"', f'version = "{bump_to}"', 1)
    old_lock_block = f'name = "ci-esta"\nversion = "{current_version}"'
    new_lock_block = f'name = "ci-esta"\nversion = "{bump_to}"'
    assert old_lock_block in lock_text
    bumped_lock = lock_text.replace(old_lock_block, new_lock_block, 1)

    (project_dir / "pyproject.toml").write_text(bumped_pyproject, encoding="utf-8")
    (project_dir / "uv.lock").write_text(bumped_lock, encoding="utf-8")
    return project_dir


def _run_verify_cli(
    project_dir: Path,
    *,
    python_version: str,
    release_please_config: str = "",
    uv_executable: str = "uv",
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    run_env = dict(os.environ if env is None else env)
    run_env["VERIFY_WORKING_DIRECTORY"] = str(project_dir)
    run_env["VERIFY_PYTHON_VERSION"] = python_version
    run_env["VERIFY_RELEASE_PLEASE_CONFIG"] = release_please_config
    return subprocess.run(
        [sys.executable, str(VERIFY_SCRIPT), "--uv-executable", uv_executable],
        cwd=project_dir,
        check=False,
        capture_output=True,
        text=True,
        env=run_env,
    )


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_action_provisions_explicit_python_before_setup_uv_with_cache_disabled_and_no_installs() -> None:
    """INVARIANT (I1, I2): Explicit Python activates before setup-uv; cache disabled; no dependency install."""
    action = _load_action()
    inputs = action["inputs"]
    assert inputs["python-version"]["required"] is True
    assert inputs["uv-version"]["required"] is False
    assert inputs["uv-version"]["default"] == ""
    assert inputs["working-directory"]["default"] == "."
    assert inputs["release-please-config"]["default"] == ""

    steps = action["runs"]["steps"]
    setup_python_idx = next(
        (i for i, step in enumerate(steps) if str(step.get("uses", "")).startswith("actions/setup-python@")),
        None,
    )
    caller_uv_idx = next((i for i, step in enumerate(steps) if step.get("id") == "caller-uv"), None)
    setup_uv_idx = next(
        (i for i, step in enumerate(steps) if str(step.get("uses", "")).startswith("astral-sh/setup-uv@")),
        None,
    )
    verify_idx = next((i for i, step in enumerate(steps) if step.get("id") == "verify"), None)

    assert setup_python_idx is not None
    assert caller_uv_idx is not None
    assert setup_uv_idx is not None
    assert verify_idx is not None
    assert setup_python_idx < caller_uv_idx < setup_uv_idx < verify_idx

    setup_python = steps[setup_python_idx]
    assert setup_python["uses"] == "actions/setup-python@v6.3.0"
    assert setup_python["with"] == {"python-version": "${{ inputs.python-version }}"}
    assert "cache" not in setup_python["with"]

    setup_uv = steps[setup_uv_idx]
    assert re.fullmatch(r"astral-sh/setup-uv@v10\.\d+\.\d+", setup_uv["uses"])
    assert setup_uv["if"] == "${{ steps.caller-uv.outputs.available != 'true' }}"
    assert setup_uv["with"]["enable-cache"] is False
    assert setup_uv["with"]["python-version"] == "${{ inputs.python-version }}"
    assert setup_uv["with"]["version"] == "${{ inputs.uv-version }}"
    assert setup_uv["with"]["working-directory"] == "${{ inputs.working-directory }}"
    assert "activate-environment" not in setup_uv["with"]

    verify_step = steps[verify_idx]
    assert verify_step["working-directory"] == "${{ inputs.working-directory }}"
    assert verify_step["env"]["VERIFY_PYTHON_VERSION"] == "${{ inputs.python-version }}"
    assert verify_step["env"]["VERIFY_RELEASE_PLEASE_CONFIG"] == "${{ inputs.release-please-config }}"

    # No step may hide failures or install project dependencies.
    for step in steps:
        assert "continue-on-error" not in step
        run_cmd = str(step.get("run", ""))
        assert "uv sync" not in run_cmd
        assert "uv pip install" not in run_cmd
        assert "pip install" not in run_cmd


@pytest.mark.skipif(shutil.which("bash") is None or os.name != "posix", reason="POSIX bash probe for caller-uv step")
@pytest.mark.parametrize(
    ("fake_uv_body", "requested_version", "expected_available"),
    [
        ("#!/usr/bin/env bash\necho 'uv 0.11.19 (abc123 2026-01-01)'\n", "0.11.19", "true"),
        ("#!/usr/bin/env bash\necho 'uv 0.12.6 (def456 2026-08-01)'\n", "0.11.19", "false"),
        ("#!/usr/bin/env bash\necho 'uv 0.12.6 (def456 2026-08-01)'\n", "", "true"),
        ("#!/usr/bin/env bash\necho 'uv 0.11.19'\n", "  0.11.19  ", "true"),
        ("#!/usr/bin/env bash\nexit 127\n", "", "false"),
        ("#!/usr/bin/env bash\necho 'not-astral 1.0.0'\n", "", "false"),
        ("#!/usr/bin/env bash\ntrue\n", "", "false"),
        (None, "0.11.19", "false"),
        (None, "", "false"),
    ],
    ids=[
        "exact-match-reuses",
        "version-mismatch-installs",
        "unpinned-reuses-working-uv",
        "trimmed-exact-match-reuses",
        "broken-uv-falls-back-to-setup-uv",
        "non-uv-banner-falls-back-to-setup-uv",
        "empty-banner-falls-back-to-setup-uv",
        "missing-uv-pinned-installs",
        "missing-uv-unpinned-installs",
    ],
)
def test_caller_uv_discovery_step_honors_uv_version_pin(
    tmp_path: Path,
    fake_uv_body: str | None,
    requested_version: str,
    expected_available: str,
) -> None:
    """INVARIANT (I2): Caller uv is reused only when executable and matching uv-version (when pinned)."""
    action = _load_action()
    caller_step = next(step for step in action["runs"]["steps"] if step.get("id") == "caller-uv")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    bash_path = shutil.which("bash")
    assert bash_path is not None
    for tool in ("bash", "tr", "sed", "awk"):
        tool_path = shutil.which(tool)
        assert tool_path is not None
        (bin_dir / tool).symlink_to(tool_path)

    if fake_uv_body is not None:
        uv_shim = bin_dir / "uv"
        uv_shim.write_text(fake_uv_body, encoding="utf-8")
        uv_shim.chmod(0o755)

    github_output = tmp_path / "github_output.txt"
    github_output.write_text("", encoding="utf-8")

    completed = subprocess.run(
        [bash_path, "-euo", "pipefail", "-c", caller_step["run"]],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
        env={
            "PATH": str(bin_dir),
            "GITHUB_OUTPUT": str(github_output),
            "REQUESTED_UV_VERSION": requested_version,
        },
    )
    assert completed.returncode == 0
    assert github_output.read_text(encoding="utf-8").strip() == f"available={expected_available}"


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary required for offline lock verification")
def test_cold_interpreter_fails_without_python_on_path_and_passes_after_provisioning(tmp_path: Path) -> None:
    """INVARIANT (I1, I2, I3): Real cold offline uv lock fails without provisioned Python and passes once provisioned."""
    uv_path = shutil.which("uv")
    assert uv_path is not None

    project_dir = _stage_real_repo_lock_bump(tmp_path / "repo")
    lock_path = project_dir / "uv.lock"
    lock_digest_before = _sha256(lock_path)

    cold_cache = tmp_path / "cold-uv-cache"
    empty_managed_python = tmp_path / "empty-uv-python"
    empty_path_dir = tmp_path / "empty-path"
    for directory in (cold_cache, empty_managed_python, empty_path_dir):
        directory.mkdir()

    base_env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("UV_") and key != "PATH"
    }
    base_env["UV_CACHE_DIR"] = str(cold_cache)
    base_env["UV_PYTHON_INSTALL_DIR"] = str(empty_managed_python)

    # Control 1: Cold interpreter absence (mirrors setup-uv without setup-python on PATH).
    cold_result = _run_verify_cli(
        project_dir,
        python_version=CURRENT_PYTHON_MINOR,
        uv_executable=uv_path,
        env=base_env | {"PATH": str(empty_path_dir)},
    )
    assert cold_result.returncode == 1
    assert f"No interpreter found for Python {CURRENT_PYTHON_MINOR}" in cold_result.stderr
    assert _sha256(lock_path) == lock_digest_before
    assert not (project_dir / ".venv").exists()
    assert list(cold_cache.iterdir()) == []

    # Control 2: After provisioning the explicit interpreter onto PATH, offline check succeeds
    # even when a stale ambient UV_PYTHON points to an unavailable version (explicit --python wins).
    provisioned_result = _run_verify_cli(
        project_dir,
        python_version=CURRENT_PYTHON_MINOR,
        uv_executable=uv_path,
        env=base_env | {"PATH": str(STANDALONE_PYTHON_DIR), "UV_PYTHON": "3.99"},
    )
    assert provisioned_result.returncode == 0, provisioned_result.stderr
    assert f"Verified uv.lock offline with Python {CURRENT_PYTHON_MINOR}" in provisioned_result.stdout
    assert _sha256(lock_path) == lock_digest_before
    assert not (project_dir / ".venv").exists()
    assert list(cold_cache.iterdir()) == []


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary required for offline lock verification")
@pytest.mark.parametrize(
    "mutation",
    ["invalid-dependency", "stale-lock-version", "corrupted-lock"],
)
def test_offline_lock_rejects_invalid_dependency_and_lock_drift_without_modifying_lock(
    tmp_path: Path, mutation: str
) -> None:
    """INVARIANT (I3): Invalid dependency, stale lock, or corrupted lock fails offline and never mutates uv.lock."""
    uv_path = shutil.which("uv")
    assert uv_path is not None

    project_dir = _stage_real_repo_lock_bump(tmp_path / "repo")
    pyproject_path = project_dir / "pyproject.toml"
    lock_path = project_dir / "uv.lock"

    if mutation == "invalid-dependency":
        pyproject_path.write_text(
            pyproject_path.read_text(encoding="utf-8").replace("httpx>=0.28,<1", "httpx>=99.0,<100", 1),
            encoding="utf-8",
        )
    elif mutation == "stale-lock-version":
        pyproject_path.write_text(
            pyproject_path.read_text(encoding="utf-8").replace('version = "1.99.0"', 'version = "2.0.0"', 1),
            encoding="utf-8",
        )
    elif mutation == "corrupted-lock":
        lock_path.write_text(lock_path.read_text(encoding="utf-8") + "\n[[package]\n", encoding="utf-8")

    lock_digest_before = _sha256(lock_path)
    cold_cache = tmp_path / "cold-uv-cache"
    empty_managed_python = tmp_path / "empty-uv-python"
    cold_cache.mkdir()
    empty_managed_python.mkdir()
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith("UV_") and key != "PATH"
    } | {
        "PATH": str(STANDALONE_PYTHON_DIR),
        "UV_CACHE_DIR": str(cold_cache),
        "UV_PYTHON_INSTALL_DIR": str(empty_managed_python),
    }

    result = _run_verify_cli(
        project_dir,
        python_version=CURRENT_PYTHON_MINOR,
        uv_executable=uv_path,
        env=env,
    )
    assert result.returncode == 1
    assert "uv lock --locked --offline failed" in result.stderr
    assert _sha256(lock_path) == lock_digest_before
    assert not (project_dir / ".venv").exists()


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv binary required for offline lock verification")
def test_release_please_config_validation_runs_only_when_supplied_and_normalizes_pep503(tmp_path: Path) -> None:
    """INVARIANT (I4): release-please-config.json package-name is checked only when supplied, using PEP 503."""
    uv_path = shutil.which("uv")
    assert uv_path is not None

    project_dir = _stage_minimal_locked_project(
        tmp_path / "subpkg",
        uv_executable=uv_path,
        package_name="Example__Pkg.Tools",
        version="1.2.0",
    )

    # Even with a mismatched config on disk, omitting release-please-config skips config validation.
    (project_dir / "release-please-config.json").write_text(
        json.dumps({"packages": {".": {"package-name": "unrelated-pkg"}}}),
        encoding="utf-8",
    )
    skipped = _run_verify_cli(
        project_dir,
        python_version=CURRENT_PYTHON_MINOR,
        release_please_config="",
        uv_executable=uv_path,
    )
    assert skipped.returncode == 0, skipped.stderr

    # Supplying release-please-config catches the mismatch.
    mismatched = _run_verify_cli(
        project_dir,
        python_version=CURRENT_PYTHON_MINOR,
        release_please_config="release-please-config.json",
        uv_executable=uv_path,
    )
    assert mismatched.returncode == 1
    assert "does not match pyproject.toml [project].name" in mismatched.stderr

    # PEP 503 equivalent name passes when supplied.
    (project_dir / "release-please-config.json").write_text(
        json.dumps({"packages": {".": {"package-name": "example-pkg-tools"}}}),
        encoding="utf-8",
    )
    matched = _run_verify_cli(
        project_dir,
        python_version=CURRENT_PYTHON_MINOR,
        release_please_config="release-please-config.json",
        uv_executable=uv_path,
    )
    assert matched.returncode == 0, matched.stderr
    assert "release-please-config.json package-name" in matched.stdout


@pytest.mark.parametrize(
    ("config_arg", "config_content", "expected_error"),
    [
        ("missing.json", None, "Missing release-please-config"),
        ("../outside.json", None, "escapes working-directory"),
        ("/etc/passwd", None, "must be relative to working-directory"),
        ("release-please-config.json", '["not-an-object"]', "must be a JSON object"),
        ("release-please-config.json", '{"packages": {".": {"package-name": "a", "package-name": "b"}}}', "Duplicate JSON key"),
        ("release-please-config.json", '{"packages": {}}', "missing a root packages['.'] object"),
        ("release-please-config.json", '{"packages": {".": {}}}', "non-empty string 'package-name'"),
    ],
    ids=[
        "missing-file",
        "parent-traversal",
        "absolute-path",
        "non-object-json",
        "duplicate-json-key",
        "missing-root-package",
        "missing-package-name",
    ],
)
def test_release_please_config_validation_fails_closed_on_invalid_inputs(
    tmp_path: Path,
    config_arg: str,
    config_content: str | None,
    expected_error: str,
) -> None:
    """INVARIANT (I4): Malformed, missing, or escaping release-please-config fails closed."""
    module = _load_verify_module()
    project_dir = tmp_path / "pkg"
    project_dir.mkdir()
    (project_dir / "pyproject.toml").write_text('[project]\nname = "example-pkg"\nversion = "1.0.0"\n', encoding="utf-8")
    (project_dir / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (tmp_path / "outside.json").write_text(json.dumps({"packages": {".": {"package-name": "example-pkg"}}}), encoding="utf-8")
    if config_content is not None:
        (project_dir / config_arg).write_text(config_content, encoding="utf-8")

    with pytest.raises(ValueError, match=re.escape(expected_error)):
        module.verify_release_lock(
            project_dir,
            python_version=CURRENT_PYTHON_MINOR,
            release_please_config=config_arg,
            uv_executable="uv",
        )


@pytest.mark.parametrize("bad_python", ["", "   ", "--offline", "3.14\n--extra"])
def test_verify_rejects_empty_or_flag_like_python_version(tmp_path: Path, bad_python: str) -> None:
    """INVARIANT (I1): Empty, multiline, or flag-like python-version values fail closed before running uv."""
    module = _load_verify_module()
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "example-pkg"\nversion = "1.0.0"\n', encoding="utf-8")
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")

    with pytest.raises(ValueError, match="Invalid python-version specification"):
        module.verify_release_lock(tmp_path, python_version=bad_python)


@pytest.mark.parametrize("missing_file", ["pyproject.toml", "uv.lock"])
def test_verify_requires_pyproject_and_uv_lock(tmp_path: Path, missing_file: str) -> None:
    """INVARIANT (I3): Missing pyproject.toml or uv.lock fails closed before running uv."""
    module = _load_verify_module()
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "example-pkg"\nversion = "1.0.0"\n', encoding="utf-8")
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")
    (tmp_path / missing_file).unlink()

    with pytest.raises(ValueError, match=f"Missing required release file: {re.escape(missing_file)}"):
        module.verify_release_lock(tmp_path, python_version=CURRENT_PYTHON_MINOR)


def test_verify_reports_missing_uv_executable(tmp_path: Path) -> None:
    """INVARIANT (I2): Missing uv executable fails closed with an actionable diagnostic."""
    module = _load_verify_module()
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "example-pkg"\nversion = "1.0.0"\n', encoding="utf-8")
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")

    with pytest.raises(ValueError, match="uv executable not found"):
        module.verify_release_lock(
            tmp_path,
            python_version=CURRENT_PYTHON_MINOR,
            uv_executable=str(tmp_path / "nonexistent-uv-binary"),
        )


@pytest.mark.skipif(os.name != "posix", reason="POSIX executable shim falsifies verify.py post-condition guards")
@pytest.mark.parametrize(
    ("shim_body", "expected_error"),
    [
        ("#!/usr/bin/env bash\necho '# mutated' >> uv.lock\nexit 0\n", "uv.lock was modified"),
        ("#!/usr/bin/env bash\nmkdir -p .venv\nexit 0\n", "unexpectedly created .venv"),
    ],
    ids=["mutated-lock-rejected", "created-venv-rejected"],
)
def test_verify_post_condition_guards_reject_lock_mutation_and_venv_creation(
    tmp_path: Path, shim_body: str, expected_error: str
) -> None:
    """INVARIANT (I3): Even if a uv binary exits 0, mutating uv.lock or creating .venv fails verification."""
    module = _load_verify_module()
    project_dir = tmp_path / "repo"
    project_dir.mkdir()
    (project_dir / "pyproject.toml").write_text('[project]\nname = "example-pkg"\nversion = "1.0.0"\n', encoding="utf-8")
    (project_dir / "uv.lock").write_text("version = 1\n", encoding="utf-8")

    fake_uv = tmp_path / "fake-uv"
    fake_uv.write_text(shim_body, encoding="utf-8")
    fake_uv.chmod(0o755)

    with pytest.raises(ValueError, match=re.escape(expected_error)):
        module.verify_release_lock(
            project_dir,
            python_version=CURRENT_PYTHON_MINOR,
            uv_executable=str(fake_uv),
        )


def test_action_registration_docs_link_action_contract() -> None:
    """INVARIANT: Action README exists and is registered in actions/README.md."""
    assert README_FILE.is_file()
    catalog = CATALOG_FILE.read_text(encoding="utf-8")
    assert "[`verify-release-lock`](verify-release-lock/README.md)" in catalog
