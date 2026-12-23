"""
The names and links the sticky signs itself with, and where its drawings live.

The board's drawings are SVGs in this repository's `docs/assets/board`: GitHub serves them as
`image/svg+xml` and proxies them into comments. Comments already posted keep loading them from
`main`, so change a drawing's meaning by adding a new name, never by editing or deleting one.
"""

from __future__ import annotations

from dataclasses import dataclass

CI_ESTA = "CI-esta"
CI_ESTA_URL = "https://github.com/gigaverse-app/ci-esta"
CI_ESTA_DOCS_URL = f"{CI_ESTA_URL}/blob/main/docs/github-actions-observability.md"
ASSETS_URL = "https://raw.githubusercontent.com/gigaverse-app/ci-esta/main/docs/assets"
SELECTIVE_URL = "https://github.com/gigaverse-app/pytest-selective"

GREEN = "2EA043"
RED = "CF222E"
AMBER = "D29922"
BLUE = "2563EB"
GREY = "6E7781"


@dataclass(frozen=True)
class Badge:
    """One figure in a fold's title; every value is a number the reporter computed."""

    label: str
    value: str
    color: str

    @property
    def summary(self) -> str:
        """The same figure in an expander headline, without presentation markup."""
        return f"{self.label}: unavailable" if self.value == "unavailable" else f"{self.value} {self.label}"


def quantity(label: str, count: int, total: int, unit: str) -> Badge:
    return Badge(label, f"{count:,} / {total:,} {unit}", BLUE)


def unavailable(label: str) -> Badge:
    return Badge(label, "unavailable", GREY)
