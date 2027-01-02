"""Adapt the collector's environment and files to the shared baseline policy."""

import os
from pathlib import Path

from pydantic import ValidationError

from ci_esta.testing.baseline_policy import FailureEvidence, collect_plan


def read_paths(path: str) -> tuple[str, ...] | None:
    file = Path(path)
    return tuple(file.read_text(encoding="utf-8").splitlines()) if path and file.is_file() else None


def _serialize_paths(paths: tuple[str, ...] | None) -> str | None:
    """Serialize paths as lines only when `str.splitlines()` recovers the exact tuple."""
    if paths is None:
        return None
    # Enforcement point: newline-delimited handoff files cannot represent embedded line
    # separators (`\n`, `\r`, U+2028, etc.); drop the file so selection falls back conservatively.
    serialized = "".join(value + "\n" for value in paths)
    return serialized if tuple(serialized.splitlines()) == paths else None


def main() -> None:
    env = os.environ
    try:
        failures = FailureEvidence(
            sha=env.get("FAILED_SHA", ""),
            complete=env.get("FAILURES_COMPLETE") == "true",
            truncated=env.get("FAILURES_TRUNCATED") != "false",
            stale=env.get("FAILURES_STALE", "-1"),
            invalid=env.get("FAILURES_INVALID", "-1"),
            count=env.get("FAILURES_COUNT", "0"),
            paths=read_paths(env.get("FAILURES_FILE", "")) or (),
        )
    except ValidationError:
        # Unreadable evidence is not a reusable failure receipt.
        failures = FailureEvidence()
    result = collect_plan(
        Path.cwd(),
        event=env["EVENT_NAME"],
        head=env["CURRENT_SHA"],
        pr_base=env.get("PR_BASE_SHA", ""),
        before=env.get("BEFORE_SHA", ""),
        validated=env.get("PR_INCREMENTAL_BASE_SHA", ""),
        failures=failures,
        complete_paths=read_paths("complete-pr-paths.txt"),
    )
    primary_text = _serialize_paths(result.primary.paths)
    alternate_text = _serialize_paths(result.alternate.paths) if result.alternate is not None else None
    for name, text in (("changed-files.txt", primary_text), ("alternate-changed-files.txt", alternate_text)):
        path = Path(name)
        path.unlink(missing_ok=True)
        if text is not None:
            path.write_text(text, encoding="utf-8")
    Path("changed-files.tmp").unlink(missing_ok=True)
    print(f"::notice::{result.primary.reason}")
    if primary_text is None:
        print("::warning::Complete change evidence unavailable; selector will run the full suite")
    alternate_base = result.alternate.base if result.alternate else ""
    with Path(env["GITHUB_OUTPUT"]).open("a") as output:
        output.write(
            f"base={result.primary.base}\nreused-failures={str(result.reused_failures).lower()}\n"
            f"alternate-base={alternate_base}\n"
        )


if __name__ == "__main__":
    main()
