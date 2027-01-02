"""Prove standard import-linter contracts and lazy dependency boundaries against real package imports."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


def _run_import_linter(tmp_path: Path, root: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-c",
            "from importlinter.cli import lint_imports_command; lint_imports_command()",
            "--config",
            str(root / "importlinter.toml"),
            "--no-cache",
        ],
        cwd=tmp_path,
        env={**os.environ, "PYTHONPATH": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=30,
    )


@pytest.mark.parametrize("forbidden", [False, True])
def test_diagnostics_contract_detects_pytest_dependency(tmp_path: Path, forbidden: bool) -> None:
    root = Path(__file__).resolve().parents[2]
    shutil.copytree(root / "src/ci_esta", tmp_path / "ci_esta", ignore=shutil.ignore_patterns("__pycache__"))
    if forbidden:
        with (tmp_path / "ci_esta/diagnostics/__init__.py").open("a", encoding="utf-8") as output:
            output.write("\nimport pytest\n")
    result = _run_import_linter(tmp_path, root)
    assert result.returncode == int(forbidden), result.stdout + result.stderr
    expected = (
        "Generic runner diagnostics remain independent of pytest and report generation BROKEN"
        if forbidden
        else "Generic runner diagnostics remain independent of pytest and report generation KEPT"
    )
    assert expected in result.stdout
    assert "Native selection core remains independent of language adapters and pytest KEPT" in result.stdout
    assert "Cargo adapter remains independent of Bun adapter KEPT" in result.stdout
    assert "Bun adapter remains independent of Cargo adapter KEPT" in result.stdout
    assert "Language adapters stay independent of lane resolution and planning KEPT" in result.stdout


def test_adapter_lane_independence_contract_detects_lane_inference_import(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    shutil.copytree(root / "src/ci_esta", tmp_path / "ci_esta", ignore=shutil.ignore_patterns("__pycache__"))
    with (tmp_path / "ci_esta/testing/bun/runtime.py").open("a", encoding="utf-8") as output:
        output.write("\nimport ci_esta.testing.lane_inference\n")
    result = _run_import_linter(tmp_path, root)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Language adapters stay independent of lane resolution and planning BROKEN" in result.stdout


def test_cargo_bun_independence_contract_detects_cross_import(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    shutil.copytree(root / "src/ci_esta", tmp_path / "ci_esta", ignore=shutil.ignore_patterns("__pycache__"))
    with (tmp_path / "ci_esta/testing/cargo/__init__.py").open("a", encoding="utf-8") as output:
        output.write("\nimport ci_esta.testing.bun\n")
    result = _run_import_linter(tmp_path, root)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Cargo adapter remains independent of Bun adapter BROKEN" in result.stdout
    assert "ci_esta.testing.cargo -> ci_esta.testing.bun" in result.stdout


def test_native_core_contract_detects_bun_dependency(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    shutil.copytree(root / "src/ci_esta", tmp_path / "ci_esta", ignore=shutil.ignore_patterns("__pycache__"))
    with (tmp_path / "ci_esta/testing/native/__init__.py").open("a", encoding="utf-8") as output:
        output.write("\nimport ci_esta.testing.bun\n")
    result = _run_import_linter(tmp_path, root)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Native selection core remains independent of language adapters and pytest BROKEN" in result.stdout
    assert "ci_esta.testing.native -> ci_esta.testing.bun" in result.stdout


def test_native_core_imports_without_pytest_selective() -> None:
    """Base-install guarantee: importing `ci_esta.testing.native.*` must not require `pytest_selective`."""
    root = Path(__file__).resolve().parents[2]
    script = (
        "import importlib, importlib.abc, importlib.util, sys\n"
        "class _BlockPytestSelective(importlib.abc.MetaPathFinder):\n"
        "    def find_spec(self, fullname, path, target=None):\n"
        "        if fullname == 'pytest_selective' or fullname.startswith('pytest_selective.'):\n"
        "            raise ModuleNotFoundError(fullname)\n"
        "        return None\n"
        "sys.meta_path.insert(0, _BlockPytestSelective())\n"
        "for mod in ('models', 'runner', 'selection', 'lanes', 'report'):\n"
        "    importlib.import_module(f'ci_esta.testing.native.{mod}')\n"
        "assert 'pytest_selective' not in sys.modules\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(root / "src")},
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr
