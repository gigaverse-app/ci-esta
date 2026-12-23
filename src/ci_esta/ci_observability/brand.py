"""
The names, links, banner and badges the sticky signs itself with, and where its drawings live.

The board's drawings are SVGs in this repository's `docs/assets/board`: GitHub serves them as
`image/svg+xml` and proxies them into comments. Comments already posted keep loading them from
`main`, so change a drawing's meaning by adding a new name, never by editing or deleting one.

The banner comes in a light and a dark drawing, picked by the reader's theme. The run's figures under it are
shields.io badges, whose alt text keeps each figure readable when the badge service is down.
"""

from __future__ import annotations

from html import escape
from urllib.parse import quote

CI_ESTA = "CI-esta"
CI_ESTA_URL = "https://github.com/gigaverse-app/ci-esta"
CI_ESTA_DOCS_URL = f"{CI_ESTA_URL}/blob/main/docs/github-actions-observability.md"
ASSETS_URL = "https://raw.githubusercontent.com/gigaverse-app/ci-esta/main/docs/assets"
SELECTIVE_URL = "https://github.com/gigaverse-app/pytest-selective"

#: GitHub's own status palette, so the badges look native in both themes.
GREEN, RED, AMBER, BLUE, GREY = "2EA043", "CF222E", "D29922", "2563EB", "6E7781"
#: The badges' label half: dark enough to read white text on, on either theme.
BADGE_LABEL_COLOR = "24292F"


def banner() -> str:
    """The sticky's banner, linked to CI-esta, in the reader's theme."""
    return (f'<a href="{CI_ESTA_URL}"><picture>'
            f'<source media="(prefers-color-scheme: dark)" srcset="{ASSETS_URL}/sticky-banner-dark.svg">'
            f'<img alt="{CI_ESTA} pull request report" src="{ASSETS_URL}/sticky-banner-light.svg" width="640"></picture></a>')


def _shields(text: str) -> str:
    """shields.io path escaping: `-` and `_` double, a space becomes `_`, the rest is URL-quoted."""
    return quote(text.replace("-", "--").replace("_", "__").replace(" ", "_"), safe="_")


def badge(label: str, value: str, color: str) -> str:
    return (f'<img alt="{escape(f"{label}: {value}")}" src="https://img.shields.io/badge/{_shields(label)}-{_shields(value)}-{color}'
            f'?style=flat-square&amp;labelColor={BADGE_LABEL_COLOR}">')
