"""Check published action tags, including the reviewed Jog cache release."""

import re
from pathlib import Path


def test_shared_actions_use_published_versions() -> None:
    root = Path(__file__).resolve().parents[2]
    remote = re.compile(r"^\s*(?:-\s*)?uses:\s+(?!\./)(\S+)", re.MULTILINE)
    major = re.compile(r"^[^@\s]+@v[1-9][0-9]*$")
    # These publishers have no moving tag for the release line in use.
    release_only = re.compile(r"^(?:astral-sh/setup-uv@v10|aquasecurity/trivy-action@v0)\.\d+\.\d+$")
    # Restore and save share the same verified archive format and metadata contract.
    reviewed_tags = {
        "usejog/cache/restore@v1.0.1", "usejog/cache/save@v1.0.1",
        "actions/github-script@v9.0.0",
        "actions/setup-python@v6.3.0",
    }
    invalid = [
        f"{path.relative_to(root)}: {reference}"
        for path in (root / "actions").glob("*/action.y*ml")
        for reference in remote.findall(path.read_text())
        if reference not in reviewed_tags and not (major.fullmatch(reference) or release_only.fullmatch(reference))
    ]
    assert not invalid, "\n".join(invalid)
