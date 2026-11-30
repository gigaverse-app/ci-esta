"""Use, and fill, the folder where a runner keeps a package manager's downloads between jobs.

A runner that keeps packages names their root in RUNNER_PACKAGES_DIR. Once a manager's folder
exists there, jobs read and write it directly, so nothing is restored before a job or saved after
it. A job that finds no folder installs the usual way and then leaves a copy of its download cache
there for the jobs that follow.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

# The helper is stdlib-only. Source actions use src; installed wheels already expose the package.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from ci_esta.github_outputs import append_outputs


def allowed_root(allowed: str, root: str) -> bool:
    return allowed == "true" and bool(root) and os.access(root, os.W_OK | os.X_OK)


def directory(manager: str, *, allowed: str, root: str) -> str:
    """The manager's folder if an earlier job left one this job can write, else ''.

    The folder is never created here. A job that downloads into an empty one and then clones the
    files out forces every byte to disk first: 18 s for a 1.9 GB environment, against 0.1 s for
    the usual hard link from a cache beside the workspace.
    """
    if not allowed_root(allowed, root):
        return ""
    folder = Path(root) / manager
    return str(folder) if folder.is_dir() and os.access(folder, os.W_OK | os.X_OK) else ""


def seed(manager: str, source: Path, *, root: str) -> bool:
    """Publish a copy of this job's download cache as the manager's folder, unless one exists.

    The copy is built beside the folder and renamed into place, so a job never sees part of it.
    A plain copy, not a clone: cloning would wait for the source to reach the disk.
    """
    folder = Path(root) / manager
    if not root or folder.exists() or not source.is_dir():
        return False
    staging = Path(root) / f".{manager}-incoming-{os.getpid()}"
    try:
        subprocess.run(["cp", "-a", "--reflink=never", str(source), str(staging)], check=True)
        os.rename(staging, folder)
        return True
    except (OSError, subprocess.CalledProcessError):
        # Another job published first, the source changed underneath, or the disk is full.
        return False
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def main() -> None:
    mode, manager = sys.argv[1], sys.argv[2]
    root = os.environ.get("RUNNER_PACKAGES_DIR", "")
    if mode == "find":
        found = directory(manager, allowed=os.environ.get("RUNNER_PACKAGES", "true"), root=root)
        # The workflow `env` context does not hold the runner's own variables, so the action
        # learns from here whether there is a root to publish into.
        publish = allowed_root(os.environ.get("RUNNER_PACKAGES", "true"), root) and not (Path(root) / manager).exists()
        append_outputs(directory=found)
        append_outputs(publish=str(bool(publish)).lower())
        print(f"Runner-kept {manager} packages: {found or 'none yet'}")
    elif mode == "seed":
        published = seed(manager, Path(sys.argv[3]), root=root)
        print(f"Runner-kept {manager} packages published: {published}")
    else:
        raise ValueError(f"Unknown operation: {mode}")


if __name__ == "__main__":
    main()
