"""Only packaged providers can be selected. Workflow data never names code to import."""

from ci_esta.ci_observability.providers.base import PluginRate
from ci_esta.ci_observability.providers.jog import JogRate

PLUGINS: dict[str, type[PluginRate]] = {JogRate.name: JogRate}


def parse_plugins(value: str) -> tuple[str, ...]:
    names = tuple(dict.fromkeys(value.replace(",", " ").split()))
    if unknown := set(names) - PLUGINS.keys():
        raise ValueError(f"unknown runner pricing plugins: {sorted(unknown)}")
    return names


def plugin_rate(label: str, names: tuple[str, ...], repository_private: bool | None) -> PluginRate | None:
    """Ambiguity is unpriced, regardless of registry or input order."""
    matches = [rate for name in names if (rate := PLUGINS[name].match(label, repository_private)) is not None]
    return matches[0] if len(matches) == 1 else None
