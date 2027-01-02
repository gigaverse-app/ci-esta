"""Admit Bun's native selection only when Git and repository declarations prove its scope."""

from collections.abc import Sequence
from pathlib import Path

from ci_esta.git import Change, git
from ci_esta.testing.bun.graph import BunRunner
from ci_esta.testing.bun.models import (
    TEST_FILE,
    BunPolicy,
    Inventory,
    SelectionPlan,
    SelectionRequest,
)
from ci_esta.testing.bun.readers import names_untracked_inputs
from ci_esta.testing.native.selection import (
    evaluate_selection,
    read_selection_plan,
    select_affected,
)
from ci_esta.testing.native.selection import (
    safe_path as safe_path,
)


def read_inventory(path: Path, cwd: Path) -> Inventory:
    inventory = Inventory.model_validate_json(path.read_text(encoding="utf-8"))
    if len(set(inventory.files)) != len(inventory.files) or len(set(inventory.always_run_files)) != len(inventory.always_run_files):
        raise ValueError("Duplicate inventory entries")
    for file in inventory.files:
        target = cwd / file
        if (not safe_path(file) or not TEST_FILE.search(file)
                or target.is_symlink() or not target.is_file()):
            raise ValueError(f"Invalid test file: {file}")
    if not set(inventory.always_run_files).issubset(inventory.files):
        raise ValueError("Always-run tests must belong to the inventory")
    return inventory.model_copy(update={"files": sorted(inventory.files)})


def _policy(request: SelectionRequest) -> BunPolicy:
    policy = BunPolicy.model_validate_json((request.cwd / request.policy_file).read_text())
    paths = [*policy.scoped_roots, *policy.unaffected_paths, *policy.unaffected_roots,
             *policy.source_extensions, *policy.runtime_roots,
             *(path for reader in policy.reviewed_readers.values() for path in reader.inputs)]
    if not all(safe_path(path) for path in paths):
        raise ValueError("Invalid selection policy paths")
    if not all(root.endswith("/") for root in [*policy.scoped_roots, *policy.runtime_roots, *policy.unaffected_roots]):
        raise ValueError("Policy roots must end with /")
    return policy


def _legacy_policy_plan(request: SelectionRequest, plan: SelectionPlan, changes: Sequence[Change]) -> SelectionPlan:
    policy = _policy(request)

    def source(path: str) -> bool:
        return path.startswith(tuple(policy.scoped_roots)) and Path(path).suffix in policy.source_extensions

    def unaffected(path: str) -> bool:
        return path in policy.unaffected_paths or (path.startswith(tuple(policy.unaffected_roots)) and path.endswith(".md"))

    reader_inputs = [path for reader in policy.reviewed_readers.values() for path in reader.inputs]
    for change in changes:
        if (change.status not in {"A", "M"} or (not source(change.path) and not unaffected(change.path))
                or any(change.path.startswith(item) if item.endswith("/") else change.path == item for item in reader_inputs)):
            plan.reason = f"Full suite for shared, non-import, deleted or unknown input: {change.path}"
            return plan
    for entry in git(request.cwd, "ls-files", "--stage", "-z").split("\0"):
        if not entry:
            continue
        metadata, path = entry.split("\t", 1)
        if path in request.always_run_files or not path.startswith(tuple(policy.runtime_roots)):
            continue
        mode, blob, _ = metadata.split()
        if mode not in {"100644", "100755"}:
            raise ValueError(f"Non-regular source input: {path}")
        if Path(path).suffix not in policy.source_extensions:
            continue
        if names_untracked_inputs((request.cwd / path).read_text()):
            reader = policy.reviewed_readers.get(path)
            if reader is not None and reader.blob == blob:
                continue
            plan.fallback = True
            plan.reason = f"Import analysis cannot prove file-based or computed dependencies in {path}"
            return plan
    count = sum(source(change.path) for change in changes)
    plan.mode = "scoped" if count else "none"
    plan.reason = (f"Bun import analysis against {plan.base}; {count} source/test files changed" if count
                   else "Only declared unaffected inputs changed; always-run tests still execute")
    return plan


def plan_affected_tests(request: SelectionRequest) -> SelectionPlan:
    if request.policy_file:
        return evaluate_selection(request, _legacy_policy_plan)
    return select_affected(request, BunRunner(bun=request.bun, preloads=tuple(request.preloads)))


def read_test_selection(path: Path, request: SelectionRequest) -> SelectionPlan:
    return read_selection_plan(path, request, plan_affected_tests)
