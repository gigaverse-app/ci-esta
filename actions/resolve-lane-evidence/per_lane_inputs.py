"""Per-lane input scoping, glob matching, and immutable Git identity hashing.

Stdlib-only Python 3.11+ so `actions/resolve-lane-evidence` runs on any runner
without installing CI-esta's package dependencies. Reuses `local_git`'s
SHA-verified batch object reader and hardened Git environment so uncommitted
working-tree edits and replacement refs never influence receipts.
"""

from __future__ import annotations

import base64
import fnmatch
import functools
import hashlib
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Isolate import to the sibling module without duplicating local_git's SHA-verified reader.
_ACTION_DIR = str(Path(__file__).resolve().parent)
if _ACTION_DIR not in sys.path:
    sys.path.insert(0, _ACTION_DIR)

from local_git import SHA_RE, BatchObjectReader, read_object  # noqa: E402

GLOB_CHARS = frozenset("*?[")
JOB_INPUT_RE = re.compile(r"^(\.github/workflows/[^#]+)#([A-Za-z0-9_.-]+)$")
SYMLINK_MODE = "120000"
SUBMODULE_MODE = "160000"


@dataclass(frozen=True)
class TreeEntry:
    path: str
    mode: str
    sha: str


@dataclass(frozen=True)
class ParsedLaneConfigEntry:
    patterns: tuple[str, ...]
    unsupported_reason: str | None = None


@dataclass(frozen=True)
class ParsedLanesConfig:
    global_inputs: tuple[str, ...]
    lanes: dict[str, ParsedLaneConfigEntry]


@dataclass(frozen=True)
class LanePatternPlan:
    lane_patterns: tuple[str, ...]
    merged_patterns: tuple[str, ...]


@dataclass(frozen=True)
class LaneFailure:
    reason_code: str
    reason: str


def validate_pattern(raw: object, *, allow_globs: bool = True, allow_dot_root: bool = False) -> str:
    """Validate and normalize a repository-relative file path or glob pattern."""
    if not isinstance(raw, str):
        raise ValueError("input path must be a string")
    if not raw or raw != raw.strip():
        raise ValueError(f"invalid input path {raw!r}: must be non-empty without surrounding whitespace")
    if "\0" in raw or "\\" in raw:
        raise ValueError(f"invalid input path {raw!r}: backslashes and NUL bytes are forbidden")
    if raw.startswith("/") or raw.startswith("!"):
        raise ValueError(f"invalid input path {raw!r}: absolute and negated patterns are forbidden")
    if allow_dot_root and raw in {".", "./"}:
        return "**"
    normalized = raw.rstrip("/")
    if not normalized:
        raise ValueError(f"invalid input path {raw!r}: empty path")
    # Workflow job references (`<workflow>#<job>`) conservatively hash the entire workflow file.
    job_match = JOB_INPUT_RE.fullmatch(normalized)
    if job_match is not None:
        normalized = job_match.group(1)
    if "#" in normalized and job_match is None:
        # Plain paths with `#` are rejected if they look like malformed workflow job specs.
        if normalized.startswith(".github/workflows/"):
            raise ValueError(f"invalid workflow job input {raw!r}")
    parts = normalized.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError(f"invalid input path {raw!r}: empty, '.', and '..' segments are forbidden")
    if not allow_globs and any(ch in GLOB_CHARS for ch in normalized):
        raise ValueError(f"invalid exact path {raw!r}: globs are not allowed")
    return normalized


def validate_config_path(raw: object) -> str:
    """Validate `lanes-config` as a clean repository-relative file path (no globs or traversal)."""
    return validate_pattern(raw, allow_globs=False)


def _validate_pattern_list(raw: object, label: str, *, allow_dot_root: bool = False) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise ValueError(f"{label} must be a JSON array of path patterns")
    return tuple(validate_pattern(item, allow_globs=True, allow_dot_root=allow_dot_root) for item in raw)


def parse_lanes_config(raw_text: str) -> ParsedLanesConfig:
    """Parse `.github/ci-lanes.json` / `.github/test-lanes.json` strictly.

    Soundness invariants:
    - `lanes.<lane>.roots` are test-discovery roots that expand transitively through
      imports; hashing them as closed file inputs would miss edits to imported source
      files, so lanes declaring non-empty `roots` fail closed.
    - Non-empty `rules` require dynamic workflow evaluation and fail closed.
    - Configs using `extends` (e.g. `"extends": "workflow"`) must declare explicit
      `global_inputs` so workflow/lockfile inputs are never silently dropped.
    """
    try:
        document = json.loads(raw_text)
    except json.JSONDecodeError as error:
        raise ValueError(f"invalid JSON in lanes-config: {error.msg}") from error
    if not isinstance(document, dict):
        raise ValueError("lanes-config must be a JSON object")

    raw_rules = document.get("rules")
    if raw_rules is not None:
        if not isinstance(raw_rules, list):
            raise ValueError("lanes-config 'rules' must be a JSON array")
        if raw_rules:
            raise ValueError(
                "lanes-config declares 'rules', which require dynamic workflow evaluation; "
                "declare explicit closed 'inputs' and 'global_inputs' for per-lane reuse"
            )

    raw_lanes = document.get("lanes")
    if not isinstance(raw_lanes, dict) or not raw_lanes:
        raise ValueError("lanes-config must define a non-empty 'lanes' object")

    has_explicit_global_inputs = False
    if "global_inputs" in document and document["global_inputs"] is not None:
        global_inputs = _validate_pattern_list(document["global_inputs"], "global_inputs")
        has_explicit_global_inputs = True
    else:
        graph = document.get("graph")
        if isinstance(graph, dict) and isinstance(graph.get("global_inputs"), list):
            global_inputs = _validate_pattern_list(graph["global_inputs"], "graph.global_inputs")
            has_explicit_global_inputs = True
        else:
            global_inputs = ()

    raw_extends = document.get("extends")
    if raw_extends is not None and raw_extends != "" and not has_explicit_global_inputs:
        raise ValueError(
            "lanes-config uses 'extends' without explicit 'global_inputs'; "
            "declare explicit closed 'global_inputs' so workflow and lockfile edits cannot be missed"
        )

    lanes: dict[str, ParsedLaneConfigEntry] = {}
    for name, value in raw_lanes.items():
        if not isinstance(name, str) or not name.strip():
            raise ValueError("lane names in lanes-config must be non-empty strings")
        if not isinstance(value, dict):
            raise ValueError(f"lanes.{name} must be a JSON object")
        unaffected = value.get("unaffected_by")
        if unaffected is not None:
            _validate_pattern_list(unaffected, f"lanes.{name}.unaffected_by")
            if unaffected:
                lanes[name] = ParsedLaneConfigEntry(
                    patterns=(),
                    unsupported_reason=(
                        f"lane '{name}' declares unaffected_by, which requires whole-tree evaluation"
                    ),
                )
                continue
        roots_list = _validate_pattern_list(
            value.get("roots", []), f"lanes.{name}.roots", allow_dot_root=True
        )
        if roots_list:
            lanes[name] = ParsedLaneConfigEntry(
                patterns=(),
                unsupported_reason=(
                    f"lane '{name}' declares test-discovery 'roots', which expand transitively "
                    "through imports and cannot be hashed as closed file inputs"
                ),
            )
            continue
        inputs_list = _validate_pattern_list(value.get("inputs", []), f"lanes.{name}.inputs")
        combined = tuple(sorted(set(inputs_list)))
        if not combined:
            raise ValueError(f"lanes.{name} must declare non-empty 'inputs'")
        lanes[name] = ParsedLaneConfigEntry(patterns=combined)

    return ParsedLanesConfig(global_inputs=tuple(sorted(set(global_inputs))), lanes=lanes)


def parse_lane_input_paths(raw_json: str) -> dict[str, tuple[str, ...]]:
    """Parse the `lane-input-paths` JSON object strictly."""
    try:
        document = json.loads(raw_json)
    except json.JSONDecodeError as error:
        raise ValueError(f"invalid JSON in lane-input-paths: {error.msg}") from error
    if not isinstance(document, dict):
        raise ValueError("lane-input-paths must be a JSON object mapping lane keys to path arrays")
    parsed: dict[str, tuple[str, ...]] = {}
    for key, value in document.items():
        if not isinstance(key, str) or not key.strip():
            raise ValueError("lane-input-paths keys must be non-empty strings")
        parsed[key] = tuple(sorted(set(_validate_pattern_list(value, f"lane-input-paths.{key}"))))
    return parsed


@functools.cache
def glob_forms(pattern: str) -> tuple[str, ...]:
    """Expand `**/` segments to also match zero intermediate directories (gitignore semantics)."""
    forms = {pattern}
    pending = [pattern]
    while pending:
        current = pending.pop()
        candidates = [current[3:]] if current.startswith("**/") else []
        start = current.find("/**/")
        while start != -1:
            candidates.append(current[:start] + current[start + 3 :])
            start = current.find("/**/", start + 1)
        for candidate in candidates:
            if candidate not in forms:
                forms.add(candidate)
                pending.append(candidate)
    return tuple(sorted(forms))


def pattern_matches(path: str, pattern: str) -> bool:
    """Return whether repository-relative `path` matches exact file/dir or glob `pattern`."""
    if not any(ch in GLOB_CHARS for ch in pattern):
        return path == pattern or path.startswith(f"{pattern}/")
    return any(fnmatch.fnmatchcase(path, form) for form in glob_forms(pattern))


def match_tree_entries(entries: list[TreeEntry], patterns: tuple[str, ...]) -> list[TreeEntry]:
    """Filter sorted tree entries to those matched by at least one pattern."""
    if not patterns:
        return []
    return [entry for entry in entries if any(pattern_matches(entry.path, pat) for pat in patterns)]


def resolve_lane_plans(
    lane_keys: list[str],
    *,
    planner_lane_keys: dict[str, list[str]],
    explicit_global_paths: tuple[str, ...],
    config: ParsedLanesConfig | None,
    overrides: dict[str, tuple[str, ...]] | None,
) -> tuple[tuple[str, ...], dict[str, LanePatternPlan], dict[str, LaneFailure]]:
    """Resolve merged patterns for every evidence lane key.

    Invariant: in per-lane mode, an evidence lane must be explicitly declared in
    `lanes-config` (directly or via `lane-keys`) or `lane-input-paths`; undeclared
    lanes never fall back to global inputs alone and fail closed instead.
    """
    global_patterns = tuple(
        sorted(set(explicit_global_paths) | (set(config.global_inputs) if config else set()))
    )
    reverse_lane_keys: dict[str, list[str]] = {}
    for planner_lane, evidence_keys in planner_lane_keys.items():
        if isinstance(evidence_keys, list):
            for evidence_key in evidence_keys:
                if isinstance(evidence_key, str):
                    reverse_lane_keys.setdefault(evidence_key, []).append(planner_lane)

    plans: dict[str, LanePatternPlan] = {}
    failures: dict[str, LaneFailure] = {}
    for key in lane_keys:
        matched_config_entries: list[ParsedLaneConfigEntry] = []
        if config is not None:
            if key in config.lanes:
                matched_config_entries.append(config.lanes[key])
            else:
                for planner_lane in reverse_lane_keys.get(key, ()):
                    if planner_lane in config.lanes:
                        matched_config_entries.append(config.lanes[planner_lane])

        unsupported = next(
            (entry.unsupported_reason for entry in matched_config_entries if entry.unsupported_reason),
            None,
        )
        if unsupported is not None:
            failures[key] = LaneFailure("unsupported_lane_config", unsupported)
            continue

        has_override = overrides is not None and key in overrides
        if not matched_config_entries and not has_override:
            failures[key] = LaneFailure(
                "missing_lane_inputs",
                f"lane '{key}' is not declared in lanes-config or lane-input-paths",
            )
            continue

        lane_specific: set[str] = set()
        for entry in matched_config_entries:
            lane_specific.update(entry.patterns)
        if has_override and overrides is not None:
            lane_specific.update(overrides[key])

        lane_patterns = tuple(sorted(lane_specific))
        merged_patterns = tuple(sorted(lane_specific | set(global_patterns)))
        if not merged_patterns:
            failures[key] = LaneFailure(
                "missing_lane_inputs",
                f"lane '{key}' resolved to an empty input pattern list",
            )
            continue
        plans[key] = LanePatternPlan(lane_patterns=lane_patterns, merged_patterns=merged_patterns)

    return global_patterns, plans, failures


def compute_lane_identities(
    entries: list[TreeEntry],
    *,
    global_patterns: tuple[str, ...],
    plans: dict[str, LanePatternPlan],
    normalized_blobs: dict[str, str] | None = None,
) -> tuple[dict[str, str], dict[str, LaneFailure]]:
    """Compute content-addressed `lane-inventory-v1` identities from a verified tree listing.

    Invariant: missing Git paths fail closed — if declared global patterns or a lane's
    own declared patterns match zero files in the commit tree, no identity is issued.
    """
    sorted_entries = sorted(entries, key=lambda item: item.path)
    identities: dict[str, str] = {}
    failures: dict[str, LaneFailure] = {}
    norm = normalized_blobs or {}

    if global_patterns and not match_tree_entries(sorted_entries, global_patterns):
        for key in plans:
            failures[key] = LaneFailure(
                "missing_git_paths",
                "declared global_inputs/input-paths matched no files in repository tree",
            )
        return identities, failures

    for key, plan in plans.items():
        if plan.lane_patterns and not match_tree_entries(sorted_entries, plan.lane_patterns):
            failures[key] = LaneFailure(
                "missing_git_paths",
                f"declared inputs for lane '{key}' matched no files in repository tree",
            )
            continue
        matched = match_tree_entries(sorted_entries, plan.merged_patterns)
        if not matched:
            failures[key] = LaneFailure(
                "missing_git_paths",
                f"no files in repository tree matched lane '{key}' inputs",
            )
            continue
        lines = [*(f"pattern\0{pattern}" for pattern in plan.merged_patterns)]
        for item in matched:
            effective_sha = norm.get(item.path, item.sha)
            lines.append(f"entry\0{item.path}\0{item.mode}\0{effective_sha}")
        digest = hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()
        identities[key] = f"lane-inventory-v1 {digest}"

    return identities, failures


def _walk_local_tree(reader: BatchObjectReader, tree_sha: str, prefix: str = "") -> list[TreeEntry] | None:
    tree_obj = reader.read("tree", tree_sha)
    if tree_obj is None or "tree" not in tree_obj:
        return None
    entries: list[TreeEntry] = []
    for item in tree_obj["tree"]:
        name = item["path"]
        full_path = f"{prefix}/{name}" if prefix else name
        if item["type"] == "tree":
            nested = _walk_local_tree(reader, item["sha"], full_path)
            if nested is None:
                return None
            entries.extend(nested)
        else:
            entries.append(TreeEntry(path=full_path, mode=item["mode"], sha=item["sha"]))
    return entries


def read_local_tree(workspace: str, commit_sha: str) -> list[TreeEntry] | None:
    """Read every leaf entry of `commit_sha`'s tree using SHA-verified local Git objects."""
    if not workspace or not SHA_RE.fullmatch(commit_sha):
        return None
    try:
        with BatchObjectReader(workspace) as reader:
            commit_obj = reader.read("commit", commit_sha)
            if commit_obj is None or "tree" not in commit_obj:
                return None
            entries = _walk_local_tree(reader, commit_obj["tree"]["sha"])
            if entries is None:
                return None
            entries.sort(key=lambda item: item.path)
            return entries
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return None


def read_local_blob_text(workspace: str, entries: list[TreeEntry], rel_path: str) -> tuple[str | None, str | None]:
    """Read a regular UTF-8 file from immutable local Git objects. Returns (text, error_reason)."""
    target = next((item for item in entries if item.path == rel_path), None)
    if target is None:
        return None, f"lanes-config '{rel_path}' not found in commit tree"
    if target.mode in {SYMLINK_MODE, SUBMODULE_MODE}:
        return None, f"lanes-config '{rel_path}' must be a regular file (mode {target.mode})"
    try:
        blob = read_object(workspace, "blob", target.sha)
        assert "content" in blob
        raw = base64.b64decode(blob["content"])
        return raw.decode("utf-8"), None
    except (OSError, ValueError, KeyError, UnicodeDecodeError, subprocess.SubprocessError) as error:
        return None, f"could not read lanes-config '{rel_path}': {error}"


def match_lane_candidates(
    workspace: str,
    target_sha: str,
    lane_patterns: dict[str, list[str]],
    ignore_paths: list[str],
    candidates: list[str],
) -> dict[str, dict[str, str]]:
    """Compare candidate commits (and first parents for release-only pushes) locally per lane.

    Returns `{lane_key: {candidate_sha: 'match' | 'mismatch' | 'unknown'}}`.
    """
    ignored = set(ignore_paths)
    normalized_lanes = {
        key: tuple(sorted(set(patterns)))
        for key, patterns in lane_patterns.items()
        if isinstance(patterns, list) and patterns
    }
    unknown_map = {key: {sha: "unknown" for sha in candidates} for key in normalized_lanes}
    if not workspace or not SHA_RE.fullmatch(target_sha) or not normalized_lanes or not candidates:
        return unknown_map

    def signature(entries: list[TreeEntry], patterns: tuple[str, ...]) -> list[tuple[str, str, str]]:
        return [
            (item.path, item.mode, item.sha)
            for item in match_tree_entries(entries, patterns)
            if item.path not in ignored
        ]

    try:
        with BatchObjectReader(workspace) as reader:
            target_commit = reader.read("commit", target_sha)
            if target_commit is None or "tree" not in target_commit:
                return unknown_map
            target_entries = _walk_local_tree(reader, target_commit["tree"]["sha"])
            if target_entries is None:
                return unknown_map
            target_entries.sort(key=lambda item: item.path)
            target_sigs = {key: signature(target_entries, pats) for key, pats in normalized_lanes.items()}

            results: dict[str, dict[str, str]] = {key: {} for key in normalized_lanes}
            tree_cache: dict[str, list[TreeEntry] | None] = {}

            def entries_for_commit(sha: str) -> tuple[list[TreeEntry] | None, list[dict[str, str]]]:
                commit = reader.read("commit", sha)
                if commit is None or "tree" not in commit:
                    return None, []
                tree_sha = commit["tree"]["sha"]
                if tree_sha not in tree_cache:
                    walked = _walk_local_tree(reader, tree_sha)
                    if walked is not None:
                        walked.sort(key=lambda item: item.path)
                    tree_cache[tree_sha] = walked
                return tree_cache[tree_sha], commit["parents"]

            for sha in candidates:
                if not SHA_RE.fullmatch(sha):
                    for key in normalized_lanes:
                        results[key][sha] = "unknown"
                    continue
                entries, parents = entries_for_commit(sha)
                if entries is None:
                    for key in normalized_lanes:
                        results[key][sha] = "unknown"
                    continue
                parent_entries: list[TreeEntry] | None = None
                parent_loaded = False
                for key, pats in normalized_lanes.items():
                    if signature(entries, pats) == target_sigs[key]:
                        results[key][sha] = "match"
                        continue
                    if not parents:
                        results[key][sha] = "mismatch"
                        continue
                    if not parent_loaded:
                        parent_entries, _ = entries_for_commit(parents[0]["sha"])
                        parent_loaded = True
                    if parent_entries is None:
                        results[key][sha] = "unknown"
                    elif signature(parent_entries, pats) == target_sigs[key]:
                        results[key][sha] = "match"
                    else:
                        results[key][sha] = "mismatch"
            return results
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return unknown_map


def _parse_and_resolve(payload: dict[str, Any], entries: list[TreeEntry], config_text: str | None) -> dict[str, Any]:
    lane_keys = list(payload.get("lane_keys", []))
    planner_lane_keys = payload.get("planner_lane_keys") or {}
    if not isinstance(planner_lane_keys, dict):
        planner_lane_keys = {}
    raw_global = payload.get("input_paths") or []
    try:
        explicit_global = _validate_pattern_list(raw_global, "input-paths")
    except ValueError as error:
        return {"status": "error", "reason_code": "invalid_lane_input_paths", "reason": str(error)}

    config: ParsedLanesConfig | None = None
    if config_text is not None:
        try:
            config = parse_lanes_config(config_text)
        except ValueError as error:
            return {"status": "error", "reason_code": "invalid_lanes_config", "reason": str(error)}

    overrides: dict[str, tuple[str, ...]] | None = None
    raw_overrides = str(payload.get("lane_input_paths") or "").strip()
    if raw_overrides:
        try:
            overrides = parse_lane_input_paths(raw_overrides)
        except ValueError as error:
            return {"status": "error", "reason_code": "invalid_lane_input_paths", "reason": str(error)}

    global_patterns, plans, plan_failures = resolve_lane_plans(
        lane_keys,
        planner_lane_keys=planner_lane_keys,
        explicit_global_paths=explicit_global,
        config=config,
        overrides=overrides,
    )
    normalized_blobs = payload.get("normalized_blobs")
    if not isinstance(normalized_blobs, dict):
        normalized_blobs = {}
    identities, id_failures = compute_lane_identities(
        entries,
        global_patterns=global_patterns,
        plans=plans,
        normalized_blobs={str(k): str(v) for k, v in normalized_blobs.items()},
    )
    all_failures = {**plan_failures, **id_failures}
    matched_pin_files = sorted(
        {
            entry.path
            for plan in plans.values()
            for entry in match_tree_entries(entries, plan.merged_patterns)
            if entry.path in {"uv.lock", "pyproject.toml"}
        }
    )
    return {
        "status": "ok",
        "identities": identities,
        "patterns": {key: list(plan.merged_patterns) for key, plan in plans.items()},
        "failures": {
            key: {"reason_code": fail.reason_code, "reason": fail.reason}
            for key, fail in all_failures.items()
        },
        "matched_pin_files": matched_pin_files,
    }


def handle_command(command: str, payload: dict[str, Any]) -> dict[str, Any]:
    if command == "validate-inputs":
        config_path = str(payload.get("lanes_config") or "").strip()
        raw_overrides = str(payload.get("lane_input_paths") or "").strip()
        if config_path:
            try:
                normalized_config = validate_config_path(config_path)
            except ValueError as error:
                return {"status": "error", "reason_code": "invalid_lanes_config", "reason": str(error)}
        else:
            normalized_config = ""
        overrides_empty = True
        if raw_overrides:
            try:
                parsed = parse_lane_input_paths(raw_overrides)
                overrides_empty = len(parsed) == 0
            except ValueError as error:
                return {"status": "error", "reason_code": "invalid_lane_input_paths", "reason": str(error)}
        per_lane = bool(normalized_config) or not overrides_empty
        return {"status": "ok", "per_lane": per_lane, "lanes_config": normalized_config}

    if command == "resolve-local":
        workspace = str(payload.get("workspace") or "")
        target_sha = str(payload.get("target_sha") or "")
        config_path = str(payload.get("lanes_config") or "").strip()
        if config_path:
            try:
                config_path = validate_config_path(config_path)
            except ValueError as error:
                return {"status": "error", "reason_code": "invalid_lanes_config", "reason": str(error)}
        entries = read_local_tree(workspace, target_sha)
        if entries is None:
            return {"status": "git_unavailable"}
        config_text: str | None = None
        if config_path:
            config_text, read_error = read_local_blob_text(workspace, entries, config_path)
            if read_error is not None:
                code = "missing_lanes_config" if "not found" in read_error else "invalid_lanes_config"
                return {"status": "error", "reason_code": code, "reason": read_error}
        return _parse_and_resolve(payload, entries, config_text)

    if command == "resolve-tree":
        raw_entries = payload.get("entries")
        if not isinstance(raw_entries, list):
            return {
                "status": "error",
                "reason_code": "git_tree_unavailable",
                "reason": "missing repository tree entries",
            }
        entries = [
            TreeEntry(path=str(item["path"]), mode=str(item["mode"]), sha=str(item["sha"]))
            for item in raw_entries
            if isinstance(item, dict) and item.get("type") != "tree"
        ]
        config_text = payload.get("config_text")
        if config_text is not None and not isinstance(config_text, str):
            return {
                "status": "error",
                "reason_code": "invalid_lanes_config",
                "reason": "lanes-config content must be UTF-8 text",
            }
        return _parse_and_resolve(payload, entries, config_text)

    if command == "match-candidates":
        return {
            "status": "ok",
            "matches": match_lane_candidates(
                str(payload.get("workspace") or ""),
                str(payload.get("target_sha") or ""),
                payload.get("lane_patterns") or {},
                list(payload.get("ignore_paths") or []),
                list(payload.get("candidates") or []),
            ),
        }

    return {"status": "error", "reason_code": "invalid_lane_input_paths", "reason": f"unknown command: {command}"}


def main() -> int:
    if len(sys.argv) < 2:
        print(json.dumps({"status": "error", "reason_code": "invalid_lane_input_paths", "reason": "missing command"}))
        return 1
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        if not isinstance(payload, dict):
            payload = {}
        result = handle_command(sys.argv[1], payload)
    except Exception as error:  # noqa: BLE001 - fail closed on any unexpected boundary error
        result = {"status": "error", "reason_code": "per_lane_runtime_error", "reason": str(error)}
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
