"""Use, and fill, the folder where a runner keeps a package manager's downloads between jobs.

A runner that keeps packages names their root in RUNNER_PACKAGES_DIR. Once a manager's folder
exists there, jobs read and write it directly, so nothing is restored before a job or saved after
it. A job that finds no folder installs the usual way and then leaves a copy of its download cache
there for the jobs that follow.

The same holds for a ready environment: a job leaves its synchronized .venv there under the
environment's identity, and a later job with that identity starts from a copy of it.
"""

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

# The helper is stdlib-only. Source actions use src; installed wheels already expose the package.
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from ci_esta.github_outputs import append_outputs


def allowed_root(allowed: str, root: str) -> bool:
    return allowed == "true" and bool(root) and os.access(root, os.W_OK | os.X_OK)


def roomy(root: str) -> bool:
    """Half the runner's disk stays free: jobs need the rest."""
    usage = shutil.disk_usage(root)
    return usage.free * 2 >= usage.total


def discard(folder: Path) -> None:
    """Remove a folder so that no job ever sees part of it: renamed away first, then deleted."""
    doomed = folder.with_name(f".removing-{os.getpid()}-{folder.name}")
    try:
        os.rename(folder, doomed)
    except OSError:
        return  # Another job removed it first.
    shutil.rmtree(doomed, ignore_errors=True)


def make_room(root: str) -> bool:
    """Remove the environments used longest ago until half the disk is free; say whether it is.

    Also removes what a publish or a removal left behind when its job ended under it. Downloaded
    packages are kept: they are shared by every environment and far smaller than the environments.
    """
    abandoned = time.time() - 30 * 60
    for leftover in Path(root).glob(".*"):
        if ("-incoming-" in leftover.name or leftover.name.startswith(".removing-")) and used(leftover) < abandoned:
            shutil.rmtree(leftover, ignore_errors=True)
    for environment in sorted(Path(root).glob("venv-*"), key=used):
        if roomy(root):
            break
        discard(environment)
    return roomy(root)


def used(folder: Path) -> float:
    try:
        return folder.stat().st_mtime
    except OSError:
        return 0.0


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
    if not root or folder.exists() or not source.is_dir() or not make_room(root):
        return False
    staging = Path(root) / f".{manager}-incoming-{os.getpid()}"
    try:
        copied = subprocess.run(["cp", "-a", "--reflink=never", str(source), str(staging)],
                                stderr=subprocess.PIPE, text=True, check=False)
        # The job keeps running while this copies. A file it replaced meanwhile, such as bytecode
        # Python writes through a temporary name, is gone when cp opens it; the rest is complete.
        if copied.returncode and not all("No such file or directory" in line for line in copied.stderr.splitlines()):
            print(f"Copy failed with status {copied.returncode}: {copied.stderr[-2000:]}")
            return False
        os.rename(staging, folder)
        return True
    except OSError as error:
        # Another job published first, or the disk is full.
        print(f"Not published: {error}")
        return False
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def take(name: str, destination: Path, *, allowed: str, root: str) -> bool:
    """Start `destination` as a copy of the folder an earlier job published under `name`.

    A clone where the filesystem supports it, so it costs no disk and little time, and the job
    owns its copy. Modification times are kept, which keeps the copied bytecode valid.
    """
    folder = directory(name, allowed=allowed, root=root)
    if not folder or destination.exists():
        return False
    # Marks the environment as used now, which is what make_room orders by.
    os.utime(folder)
    copied = subprocess.run(["cp", "-a", "--reflink=auto", folder, str(destination)], check=False)
    if copied.returncode:
        # The caller installs from scratch, as on a runner that kept nothing.
        shutil.rmtree(destination, ignore_errors=True)
    return copied.returncode == 0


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
    elif mode == "take":
        allowed = os.environ.get("RUNNER_PACKAGES", "true")
        started = time.monotonic()
        taken = take(manager, Path(sys.argv[3]), allowed=allowed, root=root)
        publish = allowed_root(allowed, root) and not (Path(root) / manager).exists()
        append_outputs(taken=str(taken).lower())
        append_outputs(publish=str(bool(publish)).lower())
        print(f"Runner-kept environment: {'copied in %.1f s' % (time.monotonic() - started) if taken else 'none yet'}")
    elif mode == "seed":
        started = time.monotonic()
        published = seed(manager, Path(sys.argv[3]), root=root)
        print(f"Runner-kept {manager} published: {published} after {time.monotonic() - started:.1f} s", flush=True)
    else:
        raise ValueError(f"Unknown operation: {mode}")


if __name__ == "__main__":
    main()
