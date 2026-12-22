"""Prove that the parts of a divided test file add up to the whole file.

pytest-selective can run one slow file as several parts on different shards. Each session divides the
cases it collected, so one shard alone cannot know that the others ran the rest. Every completion
receipt therefore records the part it ran, and this check reads them together.

`verify.sh` runs this file directly with the runner's own Python: keep it stdlib-only.
"""

from __future__ import annotations

import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

#: The pytest arguments the plan gave a shard for divided files, one per line. Set by `run-local`.
SHARD_ARGUMENTS_ENV = "CI_ESTA_SHARD_ARGUMENTS"


@dataclass(frozen=True)
class PartRecord:
    """Part `index` of `count` of one file: `kept` of the file's `total` cases, identified by `digest`."""

    path: str
    index: int
    count: int
    kept: int
    total: int
    digest: str


def receipt_text(status: int, parts: list[PartRecord]) -> str:
    """The exit status, then one JSON line per part.

    A verifier that predates parts reads the whole receipt as the status, so it rejects a divided file
    instead of accepting shards it cannot check.
    """
    return "".join([f"{status}\n", *(json.dumps(asdict(part)) + "\n" for part in parts)])


def read_parts(receipt: Path) -> list[PartRecord]:
    return [PartRecord(**json.loads(line)) for line in receipt.read_text(encoding="utf-8").splitlines()[1:]]


def verify_parts(records: list[PartRecord], *, whole_plan: bool) -> list[str]:
    """Fail unless every part ran once, over the same cases. Returns the files with parts elsewhere.

    With only some of the plan's shards at hand, a missing part may have run on another runner, so
    completeness is left to the check over the whole plan.
    """
    files: dict[str, list[PartRecord]] = {}
    for record in records:
        files.setdefault(record.path, []).append(record)
    elsewhere = []
    for path, parts in sorted(files.items()):
        indexes = sorted(part.index for part in parts)
        count = parts[0].count
        if {part.count for part in parts} != {count}:
            raise ValueError(f"{path}: shards disagree on the number of parts")
        if len(set(indexes)) != len(indexes):
            raise ValueError(f"{path}: a part ran more than once: {indexes} of {count}")
        if len({(part.total, part.digest) for part in parts}) != 1:
            raise ValueError(f"{path}: shards collected different cases, so a case may have run in no part")
        missing = sorted(set(range(1, count + 1)) - set(indexes))
        if not missing and sum(part.kept for part in parts) != parts[0].total:
            raise ValueError(f"{path}: the parts ran {sum(part.kept for part in parts)} of {parts[0].total} cases")
        if missing and whole_plan:
            raise ValueError(f"{path}: no shard ran part {', '.join(map(str, missing))} of {count}")
        if missing:
            elsewhere.append(path)
    return elsewhere


def main(argv: list[str]) -> int:
    first, last, shard_count = map(int, argv)
    try:
        records = [part for shard in range(first, last + 1) for part in read_parts(Path(f"pytest-status-group-{shard}"))]
        elsewhere = verify_parts(records, whole_plan=(first, last) == (1, shard_count))
    except (OSError, TypeError, ValueError) as error:
        print(f"::error::Test file parts: {error}")
        return 1
    if elsewhere:
        print(f"::notice::Shards {first}-{last} ran only some parts of {', '.join(elsewhere)}. "
              "Verify the whole plan before accepting the run.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
