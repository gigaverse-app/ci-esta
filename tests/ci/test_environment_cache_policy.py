"""Cache policy may change setup cost, never locked synchronization."""
from pathlib import Path

import pytest
import yaml

from ci_esta.testing.gha_expressions import evaluate_value


@pytest.mark.parametrize("manager", ["uv", "bun"])
def test_setup_defaults_to_auto_with_branch_scoped_jog_archives(manager: str) -> None:
    action = yaml.safe_load(Path(f"actions/setup-cached-{manager}/action.yml").read_text())
    defaults = {key: spec["default"] for key, spec in action["inputs"].items()}
    assert defaults["cache-backend"] == "auto"
    assert defaults["jog-share"] == "branch"
    save = next(step for step in action["runs"]["steps"] if step.get("id") == "jog-save")
    compression = save["with"]["compression"]
    assert evaluate_value(compression, {"inputs": defaults}) == "zstd"
    for override in ("zstd-fast", "none"):
        inputs = {**defaults, "jog-compression": override}
        assert evaluate_value(compression, {"inputs": inputs}) == override


def test_environment_cache_opt_out_retains_locked_sync():
    action = yaml.safe_load(Path('actions/setup-cached-uv/action.yml').read_text())
    steps = action['runs']['steps']
    restore = next(s for s in steps if s.get('id') == 'restore')
    save = next(s for s in steps if 'actions/cache/save@' in s.get('uses', ''))
    sync = next(s for s in steps if s.get('run', '').endswith(' sync'))
    assert action['inputs']['cache-environment']['default'] == 'true'
    assert "inputs.cache-environment == 'true'" in restore['if']
    assert "inputs.cache-environment == 'true'" in save['if']
    assert 'if' not in sync


def test_caller_uv_version_controls_install_and_environment_identity():
    action = yaml.safe_load(Path('actions/setup-cached-uv/action.yml').read_text())
    assert action['inputs']['uv-version']['default'] == '0.11.19'
    steps = action['runs']['steps']
    install = next(s for s in steps if 'astral-sh/setup-uv@' in s.get('uses', ''))
    assert install['with']['version'] == '${{ inputs.uv-version }}'
    identity = next(s for s in steps if s.get('id') == 'identity')
    assert '${{ inputs.uv-version }}' in identity['env']['CACHE_VARIANT']


def test_uv_cache_location_is_caller_owned_and_defaults_to_setup_uv():
    """An empty path keeps setup-uv's own choice; a caller path reaches it unchanged."""
    action = yaml.safe_load(Path('actions/setup-cached-uv/action.yml').read_text())
    assert action['inputs']['uv-cache-path']['default'] == ''
    install = next(s for s in action['runs']['steps'] if 'astral-sh/setup-uv@' in s.get('uses', ''))
    assert install['with']['cache-local-path'] == "${{ steps.packages.outputs.directory || inputs.uv-cache-path }}"
