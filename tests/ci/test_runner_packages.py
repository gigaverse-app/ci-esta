"""A runner that keeps packages between jobs replaces the cache service for downloads."""
import importlib.util
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[2]
SCRIPT = ROOT / 'scripts/ci/runner_packages.py'
spec = importlib.util.spec_from_file_location('runner_packages', SCRIPT)
runner_packages = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner_packages)


def steps(action):
    return yaml.safe_load((ROOT / 'actions' / action / 'action.yml').read_text())['runs']['steps']


def test_a_runner_folder_is_created_per_manager_and_reported(tmp_path):
    """Falsifies: uv and Bun share one folder, or the folder must exist beforehand."""
    assert runner_packages.directory('uv', allowed='true', root=str(tmp_path)) == str(tmp_path / 'uv')
    assert runner_packages.directory('bun', allowed='true', root=str(tmp_path)) == str(tmp_path / 'bun')
    assert (tmp_path / 'uv').is_dir() and (tmp_path / 'bun').is_dir()


@pytest.mark.parametrize(('allowed', 'root'), [('true', ''), ('false', 'ROOT')])
def test_without_a_runner_folder_or_when_the_caller_declines_the_cache_service_stays(tmp_path, allowed, root):
    """Control: hosted runners set no folder, and 'false' ignores one that exists."""
    root = root and str(tmp_path)
    assert runner_packages.directory('uv', allowed=allowed, root=root) == ''
    assert not (tmp_path / 'uv').exists()


@pytest.mark.skipif(os.geteuid() == 0, reason='root can write anywhere')
def test_a_folder_the_job_cannot_write_is_not_used(tmp_path):
    tmp_path.chmod(0o555)
    try:
        assert runner_packages.directory('uv', allowed='true', root=str(tmp_path)) == ''
    finally:
        tmp_path.chmod(0o755)


def test_the_script_writes_the_step_output(tmp_path):
    output = tmp_path / 'output'
    env = {'PATH': os.environ['PATH'], 'GITHUB_OUTPUT': str(output), 'RUNNER_PACKAGES_DIR': str(tmp_path / 'p')}
    subprocess.run([sys.executable, str(SCRIPT), 'bun'], check=True, env=env)
    assert output.read_text().strip() == f"directory={tmp_path / 'p' / 'bun'}"


def test_setup_uv_never_restores_into_or_prunes_the_runner_folder():
    """
    Falsifies: setup-uv keeps its cache on while uv downloads into the runner's folder.

    Its post step runs `uv cache prune --ci`, which deletes every prebuilt wheel for all later jobs.
    Control: with no runner folder the caller's path and GitHub's cache are used as before.
    """
    uv = steps('setup-cached-uv')
    find = next(s for s in uv if s.get('id') == 'packages')
    install = next(s for s in uv if 'astral-sh/setup-uv@' in s.get('uses', ''))
    assert uv.index(find) < uv.index(install)
    assert find['run'].endswith(' uv') and find['env']['RUNNER_PACKAGES'] == '${{ inputs.runner-packages }}'
    assert install['with']['enable-cache'] == "${{ steps.packages.outputs.directory == '' }}"
    assert install['with']['cache-local-path'] == '${{ steps.packages.outputs.directory || inputs.uv-cache-path }}'


def test_uv_clones_from_the_runner_folder_unless_the_caller_chose_a_link_mode():
    """
    Falsifies: uv keeps its default hard link, which fails across two mounts and becomes a full copy.

    Measured on a 1.9 GB environment: 19 s to copy. Control: a caller's own UV_LINK_MODE is kept.
    """
    uv = steps('setup-cached-uv')
    find = next(s for s in uv if s.get('id') == 'packages')
    link = uv[uv.index(find) + 1]
    assert link['if'] == "steps.packages.outputs.directory != '' && env.UV_LINK_MODE == ''"
    assert link['run'] == 'echo "UV_LINK_MODE=clone" >> "$GITHUB_ENV"'
    assert uv.index(link) < uv.index(next(s for s in uv if s.get('id') == 'sync'))


def test_bun_installs_from_the_runner_folder_without_a_restore_or_a_save():
    """Falsifies: the job still downloads and uploads an archive of what the runner already holds."""
    bun = steps('setup-cached-bun')
    find = next(s for s in bun if s.get('id') == 'packages')
    export = bun[bun.index(find) + 1]
    identity = next(s for s in bun if s.get('id') == 'identity')
    assert bun.index(export) < bun.index(identity)
    assert export['if'] == "steps.packages.outputs.directory != ''"
    assert export['run'] == 'echo "BUN_INSTALL_CACHE_DIR=$PACKAGES" >> "$GITHUB_ENV"'
    for name in ('restore', 'save'):
        step = next(s for s in bun if s.get('id') == name)
        assert "steps.packages.outputs.directory == ''" in step['if']
        assert "inputs.cache-downloads == 'true'" in step['if']


def test_the_environment_archive_is_not_restored_or_saved_beside_the_runner_folder():
    """
    Falsifies: a job still downloads an archive of .venv although every package is on the runner.

    Control: both steps keep the caller's cache-environment switch.
    """
    uv = steps('setup-cached-uv')
    restore = next(s for s in uv if s.get('id') == 'restore')
    save = next(s for s in uv if 'actions/cache/save@' in s.get('uses', ''))
    for step in (restore, save):
        assert "steps.packages.outputs.directory == ''" in step['if']
        assert "inputs.cache-environment == 'true'" in step['if']
