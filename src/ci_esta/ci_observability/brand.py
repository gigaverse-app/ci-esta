"""
The names and links the sticky signs itself with, and where its drawings live.

The board's drawings are SVGs in this repository's `docs/assets/board`: GitHub serves them as
`image/svg+xml` and proxies them into comments. Comments already posted keep loading them from
`main`, so change a drawing's meaning by adding a new name, never by editing or deleting one.
"""

from __future__ import annotations

CI_ESTA = "CI-esta"
CI_ESTA_URL = "https://github.com/gigaverse-app/ci-esta"
CI_ESTA_DOCS_URL = f"{CI_ESTA_URL}/blob/main/docs/github-actions-observability.md"
ASSETS_URL = "https://raw.githubusercontent.com/gigaverse-app/ci-esta/main/docs/assets"
SELECTIVE_URL = "https://github.com/gigaverse-app/pytest-selective"
