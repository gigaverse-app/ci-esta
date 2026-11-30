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


def test_a_folder_an_earlier_job_left_is_used_and_none_is_created(tmp_path):
    """
    Falsifies: the first job on a runner creates the folder and downloads into it.

    Cloning freshly downloaded files out of it forces them to disk first: 18 s for a 1.9 GB
    environment. Control: once the folder exists it is returned, per manager.
    """
    assert runner_packages.directory('uv', allowed='true', root=str(tmp_path)) == ''
    assert not (tmp_path / 'uv').exists()
    (tmp_path / 'uv').mkdir()
    assert runner_packages.directory('uv', allowed='true', root=str(tmp_path)) == str(tmp_path / 'uv')
    assert runner_packages.directory('bun', allowed='true', root=str(tmp_path)) == ''


@pytest.mark.parametrize(('allowed', 'root'), [('true', ''), ('false', 'ROOT')])
def test_without_a_runner_root_or_when_the_caller_declines_the_folder_is_ignored(tmp_path, allowed, root):
    """Control: hosted runners set no root, and 'false' ignores a folder that exists."""
    (tmp_path / 'uv').mkdir()
    assert runner_packages.directory('uv', allowed=allowed, root=root and str(tmp_path)) == ''


@pytest.mark.skipif(os.geteuid() == 0, reason='root can write anywhere')
def test_a_folder_the_job_cannot_write_is_not_used(tmp_path):
    (tmp_path / 'uv').mkdir(mode=0o555)
    assert runner_packages.directory('uv', allowed='true', root=str(tmp_path)) == ''


def test_a_job_without_a_folder_leaves_its_downloads_as_the_folder(tmp_path):
    """Falsifies: a runner's folder never appears, so every job keeps downloading."""
    source = tmp_path / 'cache'
    (source / 'archive').mkdir(parents=True)
    (source / 'archive' / 'wheel').write_text('data')
    root = tmp_path / 'root'
    root.mkdir()
    assert runner_packages.seed('uv', source, root=str(root)) is True
    assert (root / 'uv' / 'archive' / 'wheel').read_text() == 'data'
    assert [p.name for p in root.iterdir()] == ['uv']
    assert (source / 'archive' / 'wheel').exists()


def test_a_published_folder_is_never_replaced_or_merged_into(tmp_path):
    """Falsifies: a second job overwrites packages another job is reading. Control: nothing is left behind."""
    source = tmp_path / 'cache'
    source.mkdir()
    (source / 'new').write_text('new')
    root = tmp_path / 'root'
    (root / 'uv').mkdir(parents=True)
    (root / 'uv' / 'kept').write_text('kept')
    assert runner_packages.seed('uv', source, root=str(root)) is False
    assert sorted(p.name for p in (root / 'uv').iterdir()) == ['kept']
    assert [p.name for p in root.iterdir()] == ['uv']


@pytest.mark.parametrize('root', ['', 'missing-source'])
def test_nothing_is_published_without_a_root_or_a_download_cache(tmp_path, root):
    source = tmp_path / 'cache'
    if root == '':
        source.mkdir()
    target = tmp_path / 'root'
    target.mkdir()
    assert runner_packages.seed('uv', source, root=root and str(target)) is False
    assert list(target.iterdir()) == []


def outputs(tmp_path, **env):
    output = tmp_path / 'output'
    output.write_text('')
    base = {'PATH': os.environ['PATH'], 'GITHUB_OUTPUT': str(output)}
    subprocess.run([sys.executable, str(SCRIPT), 'find', 'bun'], check=True, env=base | env)
    return dict(line.split('=', 1) for line in output.read_text().splitlines())


def test_the_script_tells_the_action_whether_to_use_or_to_publish_a_folder(tmp_path):
    """Falsifies: a job publishes over a folder, or tries to publish where no runner root exists."""
    root = tmp_path / 'p'
    root.mkdir()
    assert outputs(tmp_path) == {'directory': '', 'publish': 'false'}
    assert outputs(tmp_path, RUNNER_PACKAGES_DIR=str(root)) == {'directory': '', 'publish': 'true'}
    assert outputs(tmp_path, RUNNER_PACKAGES_DIR=str(root), RUNNER_PACKAGES='false') == {'directory': '', 'publish': 'false'}
    (root / 'bun').mkdir()
    assert outputs(tmp_path, RUNNER_PACKAGES_DIR=str(root)) == {'directory': str(root / 'bun'), 'publish': 'false'}


@pytest.mark.parametrize(('action', 'manager'), [('setup-cached-uv', 'uv'), ('setup-cached-bun', 'bun')])
def test_a_job_that_found_no_folder_publishes_one_after_installing_without_waiting(action, manager):
    """
    Falsifies: the job waits for the copy, or publishes before its install succeeded.

    Control: a job that used the folder publishes nothing, and a failed copy never fails the job.
    """
    all_steps = steps(action)
    publish = next(s for s in all_steps if f' seed {manager} ' in s.get('run', ''))
    sync = next(s for s in all_steps if s.get('id') == 'sync')
    assert all_steps.index(sync) < all_steps.index(publish)
    # Not the `env` context: it does not hold the runner's own variables, so a condition on
    # env.RUNNER_PACKAGES_DIR is always false and nothing is ever published.
    assert "steps.packages.outputs.publish == 'true'" in publish['if'] and 'env.' not in publish['if']
    assert publish['run'].startswith('nohup ') and publish['run'].endswith('>/dev/null 2>&1 &')
    assert publish['continue-on-error'] is True


def test_an_environment_restored_from_its_archive_publishes_no_folder():
    """Falsifies: a job whose uv downloaded nothing publishes an almost empty folder for the next job."""
    publish = next(s for s in steps('setup-cached-uv') if ' seed uv ' in s.get('run', ''))
    assert "steps.restore.outputs.cache-hit != 'true'" in publish['if']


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
    assert find['run'].endswith(' find uv') and find['env']['RUNNER_PACKAGES'] == '${{ inputs.runner-packages }}'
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
