"""Portable uv layer planner from gigaverse-app/ci-esta. Refresh with ci-esta-image uv-layers --freeze."""

from __future__ import annotations

import argparse
import re
import tomllib
from collections.abc import Callable
from pathlib import Path


def read_layers(config: Path) -> dict[str, str]:
    """Ordered layer names mapped to optional uv groups. Service owns the remainder."""
    data = tomllib.loads(config.read_text(encoding="utf-8"))
    layers = data["layers"]
    reserved = {"service", *data.get("reserved", [])}
    groups: set[str] = set()
    for name, group in layers.items():
        if name in reserved or not re.fullmatch(r"[a-z][a-z0-9_-]*", name):
            raise ValueError(f"Invalid or reserved layer name: {name!r}")
        if not isinstance(group, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", group):
            raise ValueError(f"Invalid uv group for {name}: {group!r}")
        key = _normalize(group)
        if key in groups or key in reserved:
            raise ValueError(f"Duplicate or reserved uv group: {group}")
        groups.add(key)
        layers[name] = key
    return layers


def _normalize(group: str) -> str:
    return re.sub(r"[-_.]+", "-", group).lower()


def partition(base: str, groups: str, layers: dict[str, str], export: Callable[[str], str]) -> dict[str, str]:
    """
    Partition frozen uv exports for this interpreter, retaining hashes and VCS pins.

    Each export includes the base. The caller owns uv flags and the final full
    environment check. Only this build-time operation requires packaging.
    """
    from packaging.requirements import Requirement
    from packaging.utils import canonicalize_name, parse_wheel_filename

    remaining = {_normalize(g.strip()) for g in groups.split(",") if g.strip()}
    owners: set[str] = set()

    def take(contents: str) -> str:
        lines = []
        for line in contents.replace("\\\n", " ").splitlines():
            spec = line.partition(" --hash=")[0].strip()
            if not spec or spec.startswith("#"):
                continue
            if spec.startswith("./") and spec.endswith(".whl"):
                name = parse_wheel_filename(Path(spec).name)[0]
            else:
                requirement = Requirement(spec)
                if requirement.marker and not requirement.marker.evaluate():
                    continue
                name = canonicalize_name(requirement.name)
            if name not in owners:
                owners.add(name)
                lines.append(line + "\n")
        return "".join(lines)

    take(base)
    # Stage aliases are presentation. Keep input paths, cache mounts and RUNs
    # stable across renames by keying payloads on normalized group identities.
    outputs = dict.fromkeys(layers.values(), "")
    for group in layers.values():
        if group in remaining:
            outputs[group] = take(export(group))
            remaining.remove(group)
    outputs["service"] = take(export(groups)) if remaining else ""
    return outputs


def render(config: Path, recipe: str) -> str:
    """Refresh only the consumer's marked blocks, including the fallback layer."""
    layers = read_layers(config) | {"service": "service"}
    templates = tomllib.loads(config.read_text(encoding="utf-8"))["templates"]
    markers = re.findall(r"^# ci-esta:(begin|end) (.+)$", recipe, re.MULTILINE)
    blocks = [key for action, key in markers if action == "begin"]
    expected = [(action, key) for key in blocks for action in ("begin", "end")]
    if not templates or sorted(blocks) != sorted(templates) or markers != expected:
        raise ValueError("Expected one Dockerfile block per layer template")
    for key, template in templates.items():
        start, end = f"# ci-esta:begin {key}\n", f"# ci-esta:end {key}"
        before, _, tail = recipe.partition(start)
        if not re.fullmatch(r"[a-z][a-z0-9_-]*", key) or "@layer@" not in template or "# ci-esta:" in template:
            raise ValueError(f"Invalid layer template or markers: {key}")
        body = "\n".join(template.replace("@layer@", name).replace("@group@", group) for name, group in layers.items())
        lines = tail.splitlines(keepends=True)
        stop = next(i for i, line in enumerate(lines) if line.rstrip("\n") == end)
        recipe = before + start + body.rstrip() + "\n" + "".join(lines[stop:])
    return recipe


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("config", type=Path)
    parser.add_argument("dockerfile", type=Path)
    parser.add_argument("--check", action="store_true", help="Fail on drift without writing")
    parser.add_argument("--freeze", action="store_true", help="Bundle a standalone planner next to the config")


def sync(args: argparse.Namespace) -> None:
    config, dockerfile = args.config, args.dockerfile
    outputs = {dockerfile: render(config, dockerfile.read_text(encoding="utf-8"))}
    if args.freeze:
        outputs[config.with_name("ci_esta_uv_layers.py")] = Path(__file__).read_text(encoding="utf-8")
    for path, contents in outputs.items():
        if path.exists() and path.read_text(encoding="utf-8") == contents:
            continue
        if args.check:
            raise SystemExit(f"Stale {path}. Run uv-layers without --check.")
        path.write_text(contents, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    add_arguments(parser)
    sync(parser.parse_args())
