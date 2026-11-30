"""Find the folder where a runner keeps a package manager's downloads between jobs.

A runner that keeps packages names their folder in RUNNER_PACKAGES_DIR. Jobs on it then read
and write that folder directly, so nothing is restored before a job or saved after it.
"""

import os
import sys
from pathlib import Path

# The helper is stdlib-only. Source actions use src; installed wheels already expose the package.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from ci_esta.github_outputs import append_outputs


def directory(manager: str, *, allowed: str, root: str) -> str:
    """The manager's folder, or '' when the runner keeps none or it cannot be written."""
    if allowed != "true" or not root:
        return ""
    folder = Path(root) / manager
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError:
        return ""
    return str(folder) if os.access(folder, os.W_OK | os.X_OK) else ""


def main() -> None:
    manager = sys.argv[1]
    found = directory(manager, allowed=os.environ.get("RUNNER_PACKAGES", "true"),
                      root=os.environ.get("RUNNER_PACKAGES_DIR", ""))
    append_outputs(directory=found)
    print(f"Runner-kept {manager} packages: {found or 'none, using the cache service'}")


if __name__ == "__main__":
    main()
