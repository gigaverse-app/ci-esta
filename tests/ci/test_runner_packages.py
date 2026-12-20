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


@pytest.fixture(autouse=True)
def roomy_disk(monkeypatch):
    """Publishing depends on free space; the machine running these tests must not decide it."""
    monkeypatch.setattr(runner_packages, 'roomy', lambda _root: True)


def aged(folder, minutes):
    stamp = runner_packages.time.time() - minutes * 60
    os.utime(folder, (stamp, stamp))
    return folder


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
    assert publish['run'].startswith('nohup ') and publish['run'].endswith('.log" 2>&1 &')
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
    assert install['with']['enable-cache'] == (
        "${{ steps.packages.outputs.directory == '' && "
        "steps.restore.outputs.cache-hit != 'true' && "
        "steps.jog-restore.outputs.cache-hit != 'true' }}"
    )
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
    assert_archive_policy(bun, "cache-downloads")


def assert_archive_policy(action_steps, switch):
    """Each backend may save only after its own restore ran. A skipped restore disables both transfers."""
    for backend, prefix in (("actions/cache", ""), ("usejog/cache", "jog-")):
        restore = next(s for s in action_steps if s.get("id") == prefix + "restore")
        save = next(s for s in action_steps if s.get("uses", "").startswith(f"{backend}/save@"))
        assert restore["uses"].startswith(f"{backend}/restore@")
        assert "steps.packages.outputs.directory == ''" in restore["if"]
        assert f"inputs.{switch} == 'true'" in restore["if"]
        assert f"steps.{prefix}restore.outcome == 'success'" in save["if"]
        assert f"steps.{prefix}restore.outputs.cache-hit != 'true'" in save["if"]


def test_the_environment_archive_is_not_restored_or_saved_beside_the_runner_folder():
    """
    Falsifies: a job still downloads an archive of .venv although every package is on the runner.

    Control: the restore still honors the caller's cache-environment switch.
    """
    assert_archive_policy(steps('setup-cached-uv'), "cache-environment")


def published_environment(tmp_path):
    root = tmp_path / 'root'
    (root / 'venv-KEY' / 'lib').mkdir(parents=True)
    module = root / 'venv-KEY' / 'lib' / 'module.py'
    module.write_text('x = 1')
    os.utime(module, (1_000_000, 1_000_000))
    return root, module


def test_a_job_starts_from_the_environment_an_earlier_job_left(tmp_path):
    """
    Falsifies: every job compiles 30,000 modules again although the runner holds them compiled.

    Bytecode stays valid only while a module keeps its modification time, so the copy must keep it.
    Control: the published environment itself is untouched, and another identity finds nothing.
    """
    root, module = published_environment(tmp_path)
    destination = tmp_path / 'work' / '.venv'
    destination.parent.mkdir()
    assert runner_packages.take('venv-KEY', destination, allowed='true', root=str(root)) is True
    assert (destination / 'lib' / 'module.py').read_text() == 'x = 1'
    assert (destination / 'lib' / 'module.py').stat().st_mtime == module.stat().st_mtime == 1_000_000
    (destination / 'lib' / 'module.py').write_text('x = 2')
    assert module.read_text() == 'x = 1'
    assert runner_packages.take('venv-OTHER', tmp_path / 'work' / 'other', allowed='true', root=str(root)) is False
    assert not (tmp_path / 'work' / 'other').exists()


@pytest.mark.parametrize('case', ['existing', 'declined', 'no-root'])
def test_an_environment_is_never_copied_over_one_or_against_the_callers_choice(tmp_path, case):
    root, _ = published_environment(tmp_path)
    destination = tmp_path / '.venv'
    if case == 'existing':
        destination.mkdir()
    taken = runner_packages.take('venv-KEY', destination, allowed='false' if case == 'declined' else 'true',
                                 root='' if case == 'no-root' else str(root))
    assert taken is False
    assert not destination.exists() or list(destination.iterdir()) == []


def test_a_copy_that_fails_leaves_nothing_for_the_sync_to_trip_over(tmp_path, monkeypatch):
    """Falsifies: half an environment stays in place and the job trusts it."""
    root, _ = published_environment(tmp_path)
    destination = tmp_path / '.venv'

    def failing(command, **_):
        Path(command[-1]).mkdir()
        return subprocess.CompletedProcess(command, 1)

    monkeypatch.setattr(runner_packages.subprocess, 'run', failing)
    assert runner_packages.take('venv-KEY', destination, allowed='true', root=str(root)) is False
    assert not destination.exists()


@pytest.mark.parametrize(('stderr', 'published'), [
    ("cp: cannot open 'a/x.pyc.123' for reading: No such file or directory\n", True),
    ("cp: error writing 'b/x': No space left on device\n", False),
])
def test_a_file_the_running_job_replaced_does_not_stop_the_publish_but_a_real_failure_does(
    tmp_path, monkeypatch, stderr, published
):
    """The copy runs while the job continues, and Python writes bytecode through temporary names."""
    source = tmp_path / 'venv'
    source.mkdir()
    root = tmp_path / 'root'
    root.mkdir()

    def partial(command, **_):
        Path(command[-1]).mkdir()
        return subprocess.CompletedProcess(command, 1, stderr=stderr)

    monkeypatch.setattr(runner_packages.subprocess, 'run', partial)
    assert runner_packages.seed('venv-KEY', source, root=str(root)) is published
    assert [p.name for p in root.iterdir()] == (['venv-KEY'] if published else [])


def test_the_environments_used_longest_ago_make_room_and_packages_are_kept(tmp_path, monkeypatch):
    """
    Falsifies: once the disk is half full nothing is ever published again, or a full disk evicts jobs.

    Control: removal stops as soon as there is room, so the recently used environment survives, and
    the shared package folders are never removed.
    """
    root = tmp_path / 'root'
    for name, minutes in (('venv-old', 300), ('venv-older', 600), ('venv-recent', 5), ('uv', 900), ('bun', 900)):
        (root / name).mkdir(parents=True)
        aged(root / name, minutes)
    monkeypatch.setattr(runner_packages, 'roomy', lambda _root: not (root / 'venv-old').exists())
    source = tmp_path / 'venv'
    source.mkdir()
    assert runner_packages.seed('venv-new', source, root=str(root)) is True
    assert sorted(p.name for p in root.iterdir()) == ['bun', 'uv', 'venv-new', 'venv-recent']


def test_nothing_is_published_when_removing_every_environment_leaves_no_room(tmp_path, monkeypatch):
    """The jobs themselves fill the disk: the folder must not add to it. Control: half free publishes."""
    source = tmp_path / 'cache'
    source.mkdir()
    root = tmp_path / 'root'
    (root / 'venv-kept').mkdir(parents=True)
    monkeypatch.undo()
    usage = runner_packages.shutil.disk_usage
    monkeypatch.setattr(runner_packages.shutil, 'disk_usage', lambda _: type(usage(root))(100, 51, 49))
    assert runner_packages.seed('uv', source, root=str(root)) is False
    assert list(root.iterdir()) == []
    monkeypatch.setattr(runner_packages.shutil, 'disk_usage', lambda _: type(usage(root))(100, 50, 50))
    assert runner_packages.seed('uv', source, root=str(root)) is True


def test_copying_an_environment_marks_it_as_used(tmp_path):
    """Falsifies: the environment every job starts from is the first one removed."""
    root, _ = published_environment(tmp_path)
    before = aged(root / 'venv-KEY', 600).stat().st_mtime
    assert runner_packages.take('venv-KEY', tmp_path / '.venv', allowed='true', root=str(root)) is True
    assert (root / 'venv-KEY').stat().st_mtime > before + 3600


def test_what_an_ended_job_left_half_done_is_cleared_but_work_in_progress_is_not(tmp_path):
    """A job that ends while it publishes or removes cannot clean up after itself."""
    root = tmp_path / 'root'
    root.mkdir()
    for name, minutes in (('.uv-incoming-1', 60), ('.removing-2-venv-a', 60), ('.venv-b-incoming-3', 1), ('.other', 60)):
        (root / name).mkdir()
        aged(root / name, minutes)
    assert runner_packages.make_room(str(root)) is True
    assert sorted(p.name for p in root.iterdir()) == ['.other', '.venv-b-incoming-3']


def test_a_removed_environment_disappears_in_one_step(tmp_path, monkeypatch):
    """Falsifies: a job copies an environment while half of its files are already deleted."""
    root, _ = published_environment(tmp_path)
    seen = []
    monkeypatch.setattr(runner_packages.shutil, 'rmtree',
                        lambda path, **_: seen.append((Path(path).name, (root / 'venv-KEY').exists())))
    runner_packages.discard(root / 'venv-KEY')
    assert seen == [(f'.removing-{os.getpid()}-venv-KEY', False)]


def test_the_action_copies_the_environment_before_any_archive_and_publishes_it_after_the_sync():
    """
    Falsifies: the archive is downloaded over a copied environment, or the job waits for the publish.

    Control: the copy and the publish name the environment by its full identity, so a changed lock,
    interpreter or sync flag never receives another one's environment.
    """
    uv = steps('setup-cached-uv')
    names = [s.get('id') for s in uv]
    take = next(s for s in uv if s.get('id') == 'environment')
    publish = next(s for s in uv if ' seed "$ENVIRONMENT" ' in s.get('run', ''))
    assert names.index('identity') < names.index('environment') < names.index('restore') < names.index('sync')
    assert uv.index(next(s for s in uv if s.get('id') == 'sync')) < uv.index(publish)
    name = "venv-${{ steps.identity.outputs.key }}${{ inputs.compile-bytecode == 'true' && '-compiled' || '' }}"
    assert take['env']['ENVIRONMENT'] == publish['env']['ENVIRONMENT'] == name
    assert take['env']['RUNNER_PACKAGES'] == '${{ inputs.runner-packages }}'
    assert "steps.environment.outputs.taken != 'true'" in next(s for s in uv if s.get('id') == 'restore')['if']
    assert publish['if'] == "steps.environment.outputs.publish == 'true'"
    assert publish['run'].startswith('nohup ') and publish['run'].endswith('.log" 2>&1 &')
    assert publish['continue-on-error'] is True


@pytest.mark.parametrize(('requested', 'taken', 'compiles'), [
    ('true', 'false', True), ('true', '', True), ('true', 'true', False), ('false', 'false', False),
])
def test_a_copied_environment_is_not_compiled_again(monkeypatch, requested, taken, compiles):
    """
    Falsifies: uv walks all 30,626 modules of an environment that arrived compiled (7.8 s measured).

    Control: an environment installed in this job is compiled when the caller asked for it, and
    the action passes the sync whether the environment was copied.
    """
    spec = importlib.util.spec_from_file_location('environment_cache', ROOT / 'scripts/ci/environment_cache.py')
    environment_cache = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(environment_cache)
    monkeypatch.delenv('UV_COMPILE_BYTECODE', raising=False)
    monkeypatch.setenv('CACHE_COMPILE_BYTECODE', requested)
    monkeypatch.setenv('CACHE_ENVIRONMENT_TAKEN', taken)
    assert ('UV_COMPILE_BYTECODE' in environment_cache.sync_environment()) is compiles
    sync = next(s for s in steps('setup-cached-uv') if s.get('id') == 'sync')
    assert sync['env']['CACHE_ENVIRONMENT_TAKEN'] == '${{ steps.environment.outputs.taken }}'
