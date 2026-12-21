"""Select Playwright cases from a validated reporter snapshot. Python 3.11+, stdlib only."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile

ROOT = Path(__file__).resolve().parent


def select(groups: dict[str, list[str]], mode: str, ids: str | None) -> list[str]:
    if mode == "selected":
        requested = list(dict.fromkeys(part.strip() for part in (ids or "").split(",")))
        if "" in requested:
            raise ValueError("Provide comma-separated case IDs with --ids")
        return requested
    if ids is not None:
        raise ValueError("--ids is only allowed with --mode selected")
    if mode == "resume":
        return groups["failed"] + groups["unfinished"]
    return groups[mode]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_mutually_exclusive_group(required=True)
    commands.add_argument("--check", type=Path)
    commands.add_argument("--previous", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--mode", choices=("resume", "failed", "unfinished", "selected"))
    parser.add_argument("--ids")
    parser.add_argument("--revision", default=os.getenv("CI_ESTA_TEST_REVISION", ""))
    parser.add_argument("--target", default=os.getenv("CI_ESTA_TEST_TARGET", ""))
    args = parser.parse_args()
    if args.check and any((args.mode, args.ids, args.output)):
        parser.error("--check does not accept selection arguments")
    if args.previous and not (args.output and args.mode):
        parser.error("--previous requires --mode and --output")

    # The Playwright adapter owns the snapshot contract and native selector syntax.
    adapter = subprocess.run(
        ["node", ROOT / "recover.mjs", args.check or args.previous, args.revision, args.target],
        stdout=subprocess.PIPE,
        check=False,
    )
    if adapter.returncode:
        raise SystemExit(1)
    plan = json.loads(adapter.stdout)
    if args.check:
        if plan["errors"]:
            raise ValueError("Incomplete merged test state: " + "; ".join(plan["errors"]))
        counts = plan["counts"]
        print(
            "complete=true status=passed "
            + " ".join(f"{k}={counts[k]}" for k in ("total", "passed", "flaky", "skipped"))
        )
        return

    selected = select(plan["groups"], args.mode, args.ids)
    lines = []
    for case_id in selected:
        if case_id not in plan["entries"]:
            raise ValueError(f"Unknown testcase ID: {case_id}")
        if error := plan["invalid"].get(case_id):
            raise ValueError(error)
        lines.append(plan["entries"][case_id])

    output: Path = args.output
    if output.resolve() == args.previous.resolve():
        raise ValueError("Cannot overwrite the previous result with a test list")
    output.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=output.parent, delete=False) as temp:
        temporary = Path(temp.name)
        try:
            temp.write("".join(line + "\n" for line in lines).encode())
            temp.close()
            temporary.replace(output)
        finally:
            temporary.unlink(missing_ok=True)
    print(f"mode={args.mode} selected={len(lines)} output={output}")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError) as error:
        sys.exit(str(error))
