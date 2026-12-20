"""Frozen layer ownership, graph changes and an offline Docker build context."""

import runpy
import subprocess
import sys
from pathlib import Path

import pytest
from packaging.utils import canonicalize_name

from ci_esta.image_evidence import cli, uv_layers

DOCKERFILE = """FROM python AS base
# ci-esta:begin build
# ci-esta:end build
FROM base
# ci-esta:begin link
# ci-esta:end link
"""


def test_layers_follow_group_selection_and_only_export_uncovered_groups() -> None:
    exports = {
        "a": "Base==1 ; python_version >= '3'\nOne_Pkg==2 \\\n    --hash=sha256:abc\n",
        "b": "one-pkg==2\nOther==3\n",
        "b,a,c": "Other==3\none-pkg==2\nGit @ git+https://example.org/test.git@deadbeef\n",
    }
    seen = []

    def export(group: str) -> str:
        seen.append(group)
        return exports[group]

    layers = {"first": "a", "second": "b", "unused": "d"}
    parts = uv_layers.partition("base==1\n", "b,a,c", layers, export)
    assert set(parts) == {"a", "b", "d", "service"}
    assert parts["a"].startswith("One_Pkg==2") and "--hash=sha256:abc" in parts["a"]
    assert parts["b"] == "Other==3\n"
    assert parts["d"] == ""
    assert parts["service"] == "Git @ git+https://example.org/test.git@deadbeef\n"
    assert seen == ["a", "b", "b,a,c"]
    seen.clear()
    assert not uv_layers.partition("base==1\n", "a,b", layers, export)["service"]
    assert seen == ["a", "b"]


def test_removal_falls_back_to_remainder_and_inactive_markers_do_not_claim_packages() -> None:
    exports = {"x": "base==1\nshared==2\n./a_pkg-1.0-py3-none-any.whl\n"}
    base = "base==1\nshared==2 ; python_version < '2'\n"
    old = uv_layers.partition(base, "x", {"old": "x"}, exports.__getitem__)
    new = uv_layers.partition(base, "x", {"new": "x"}, exports.__getitem__)
    removed = uv_layers.partition(base, "x", {}, exports.__getitem__)
    assert old == new
    assert old["x"] == new["x"] == removed["service"] == "shared==2\n./a_pkg-1.0-py3-none-any.whl\n"


def test_sync_add_rename_remove_and_frozen_standalone_check(tmp_path: Path) -> None:
    recipe = tmp_path / "Dockerfile"
    config = tmp_path / "layers.toml"
    recipe.write_text(DOCKERFILE)
    script = tmp_path / "ci_esta_uv_layers.py"
    for mapping, names in [('text="a"\nvideo="b"', ["text", "video"]), ('speech="a"', ["speech"]), ("", [])]:
        config.write_text(
            f'[layers]\n{mapping}\n[templates]\nbuild="FROM base AS @layer@\\nRUN install @group@"\nlink="COPY --from=@layer@ /out /out"\n'
        )
        args = ["uv-layers", str(config), str(recipe)]
        cli.main([*args, "--freeze"])
        cli.main([*args, "--freeze", "--check"])
        contents = recipe.read_text()
        assert contents.count("FROM base AS") == contents.count("COPY --from") == len(names) + 1
        assert contents.count("RUN install a\n") == int(bool(names))
        for name in [*names, "service"]:
            assert f"FROM base AS {name}\n" in contents and f"COPY --from={name} " in contents
        command = [sys.executable, "-I", "-S", str(script), str(config), str(recipe), "--check"]
        subprocess.run(command, check=True)
        recipe.write_text(contents.replace("AS service", "AS stale"))
        assert subprocess.run(command, capture_output=True).returncode != 0
        assert "AS stale" in recipe.read_text()


@pytest.mark.parametrize("mapping", ['"../bad"="a"', 'evil="b,other"', 'old="a"\nnew="a"', 'service="extra"'])
def test_invalid_configuration_cannot_rewrite_build_graph(tmp_path: Path, mapping: str) -> None:
    config = tmp_path / "layers.toml"
    config.write_text("[layers]\n" + mapping)
    with pytest.raises(ValueError):
        uv_layers.read_layers(config)


def test_misnested_markers_cannot_consume_unmanaged_instructions(tmp_path: Path) -> None:
    config = tmp_path / "layers.toml"
    config.write_text(
        '[layers]\n[templates]\nbuild="FROM base AS @layer@\\nRUN install @group@"\nlink="COPY --from=@layer@ /out /out"\n'
    )
    misplaced = DOCKERFILE.replace("# ci-esta:end build\n", "") + "# ci-esta:end build\n"
    with pytest.raises(ValueError):
        uv_layers.render(config, misplaced)


def test_standalone_name_normalizers_follow_packaging(tmp_path: Path) -> None:
    release = Path(__file__).resolve().parents[3] / "actions/resolve-lane-evidence/release_version.py"
    normalized_name = runpy.run_path(str(release))["normalized_name"]
    config = tmp_path / "layers.toml"
    for name in ("Example__pkg.Tools", "HTTP2", "abc-._Def", "a"):
        config.write_text(f'[layers]\nexample = "{name}"\n')
        assert uv_layers.read_layers(config)["example"] == canonicalize_name(name) == normalized_name(name)
