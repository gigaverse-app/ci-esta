"""Validate GitHub Actions manifests against runner schema rules (no expressions in descriptions)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
ACTION_MANIFESTS = sorted((ROOT / "actions").glob("*/action.yml"))


@pytest.mark.parametrize("manifest", ACTION_MANIFESTS, ids=lambda p: p.parent.name)
def test_action_descriptions_contain_no_github_expressions(manifest: Path) -> None:
    """GitHub Actions runner rejects `${{ ... }}` expressions inside manifest descriptions."""
    data = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    top_desc = str(data.get("description") or "")
    assert "${{" not in top_desc, f"{manifest}: top-level description contains '${{{{' expression"

    for section in ("inputs", "outputs"):
        entries = data.get(section) or {}
        for name, spec in entries.items():
            if not isinstance(spec, dict):
                continue
            desc = str(spec.get("description") or "")
            assert "${{" not in desc, (
                f"{manifest}: {section}.{name}.description contains '${{{{' expression: {desc!r}"
            )


def test_cargo_action_manifests_declare_required_inputs_and_outputs() -> None:
    run_action = yaml.safe_load((ROOT / "actions/run-cargo-tests/action.yml").read_text(encoding="utf-8"))
    assert "shard-plan" in run_action["inputs"]
    assert "exit-code" in run_action["outputs"]
    assert "github.workspace" in run_action["inputs"]["extract-to"]["description"]

    plan_action = yaml.safe_load((ROOT / "actions/plan-cargo-shards/action.yml").read_text(encoding="utf-8"))
    assert "shards" in plan_action["outputs"]
    assert "plan-file" in plan_action["outputs"]
