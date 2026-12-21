"""Exercise the test-recovery composite action contract and outputs."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
ACTION_DIR = ROOT / "actions" / "test-recovery"


def _find_native_bash() -> str | None:
    if os.name == "posix":
        return shutil.which("bash")
    git = shutil.which("git")
    if not git:
        return None
    git_bash = Path(git).parents[1] / "bin/bash.exe"
    return str(git_bash) if git_bash.is_file() else None


def _assert_emitted_paths(github_output: Path) -> None:
    emitted = dict(line.split("=", 1) for line in github_output.read_text(encoding="utf-8").splitlines() if line)
    assert set(emitted) == {"reporter", "cli"}
    reporter = Path(emitted["reporter"])
    cli = Path(emitted["cli"])
    assert reporter.is_absolute() and reporter.resolve() == (ACTION_DIR / "reporter.mjs").resolve()
    assert cli.is_absolute() and cli.resolve() == (ACTION_DIR / "recover.py").resolve()
    assert reporter.is_file() and cli.is_file()


def test_test_recovery_composite_action_emits_absolute_reporter_and_cli_paths(tmp_path: Path) -> None:
    manifest = yaml.safe_load((ACTION_DIR / "action.yml").read_text(encoding="utf-8"))
    assert manifest["runs"]["using"] == "composite"
    assert set(manifest["outputs"]) == {"reporter", "cli"}

    [step] = manifest["runs"]["steps"]
    assert step["shell"] == "bash"
    assert step["env"]["SHARED_ACTION_PATH"] == "${{ github.action_path }}"
    native_bash = _find_native_bash()
    if not native_bash:
        pytest.skip("needs a POSIX shell")
    bash_output = tmp_path / "bash_github_output"
    subprocess.run(
        [native_bash, "-e", "-o", "pipefail", "-c", step["run"]],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
        env=os.environ
        | {
            "SHARED_ACTION_PATH": ACTION_DIR.as_posix(),
            "GITHUB_OUTPUT": str(bash_output),
        },
    )
    _assert_emitted_paths(bash_output)
