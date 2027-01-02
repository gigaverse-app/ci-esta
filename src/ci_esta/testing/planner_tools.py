"""Probe which native selector tools `plan-work` needs installed before planning.

Skips both Bun and `cargo-selective` installs when `--full` resolves to a full checkpoint
(where `plan_work` returns before building any native dependency graph), and only requests a
tool when a planned lane owns tests/targets for that runner and the binary is absent from `PATH`.
"""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path, PurePosixPath

from pytest_selective.checkpoint import full_checkpoint_reason

from ci_esta.git import tracked_files
from ci_esta.testing.bun.discovery import test_files
from ci_esta.testing.bun.runtime import version_file
from ci_esta.testing.lane_inference import LaneRunner, ResolvedLanes, resolve


def _resolve_lanes(repo: Path, config: Path | None) -> ResolvedLanes | None:
    try:
        lane_file = config
        if lane_file is not None and not lane_file.is_absolute() and (repo / lane_file).is_file():
            lane_file = repo / lane_file
        return resolve(repo, "HEAD", "HEAD", lane_file)
    except (ImportError, ValueError, OSError):
        return None


def has_bun_tests(
    repo: Path,
    config: Path | None = None,
    *,
    files: list[str] | None = None,
    resolved: ResolvedLanes | None = None,
    lanes_resolved: bool = False,
) -> bool:
    tracked = tracked_files(repo) if files is None else files
    tests = test_files(tracked)
    if not tests:
        return False
    if config is None and not (repo / ".github" / "workflows").is_dir():
        return True
    if not lanes_resolved:
        resolved = _resolve_lanes(repo, config)
    if resolved is None:
        # Conservative fallback: if lanes cannot be resolved here, keep Bun available for work_plan.
        return True
    from pytest_selective.impact_graph import within

    return any(
        within(test, root)
        for test in tests
        for lane in resolved.lanes_for(LaneRunner.BUN).values()
        for root in lane.roots
    )


def has_cargo_lanes(
    repo: Path,
    config: Path | None = None,
    *,
    files: list[str] | None = None,
    resolved: ResolvedLanes | None = None,
    lanes_resolved: bool = False,
) -> bool:
    tracked = tracked_files(repo) if files is None else files
    if not any(PurePosixPath(path).name == "Cargo.toml" for path in tracked):
        return False
    if config is None and not (repo / ".github" / "workflows").is_dir():
        return True
    if not lanes_resolved:
        resolved = _resolve_lanes(repo, config)
    if resolved is None:
        return True
    return bool(resolved.lanes_for(LaneRunner.CARGO) or resolved.lanes_for(LaneRunner.CARGO_CHECK))


def _is_full_run(full_arg: str) -> bool:
    try:
        return full_checkpoint_reason(full_arg) is not None
    except argparse.ArgumentTypeError:
        return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--config", type=Path, default=None)
    parser.add_argument("--full", default="auto")
    parser.add_argument("--install-cargo-selective", default="false")
    parser.add_argument("--github-output", type=Path, required=True)
    args = parser.parse_args(argv)

    want_cargo = args.install_cargo_selective.strip().lower() == "true"
    if _is_full_run(args.full):
        install_bun = False
        install_cargo = False
    else:
        tracked = tracked_files(args.repo)
        need_bun_check = shutil.which("bun") is None
        need_cargo_check = want_cargo and shutil.which("cargo-selective") is None
        resolved = (
            _resolve_lanes(args.repo, args.config)
            if (need_bun_check or need_cargo_check)
            and (args.config is not None or (args.repo / ".github" / "workflows").is_dir())
            else None
        )
        install_bun = need_bun_check and has_bun_tests(
            args.repo, args.config, files=tracked, resolved=resolved, lanes_resolved=True
        )
        install_cargo = need_cargo_check and has_cargo_lanes(
            args.repo, args.config, files=tracked, resolved=resolved, lanes_resolved=True
        )

    with args.github_output.open("a", encoding="utf-8") as output:
        output.write(f"install-bun={str(install_bun).lower()}\n")
        if install_bun:
            output.write(f"bun-version-file={version_file(args.repo)}\n")
        output.write(f"install-cargo-selective={str(install_cargo).lower()}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
