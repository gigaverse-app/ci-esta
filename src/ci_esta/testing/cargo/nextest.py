"""`cargo-nextest` listing, ARG_MAX-safe filtersets, merged configs, JUnit parsing, and sharding."""

from __future__ import annotations

import json
import math
import re
import tomllib
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from ci_esta.testing.junit import is_terminal_failure, local_name, parse_junit
from ci_esta.testing.native.models import JsonContract
from ci_esta.testing.scheduling import balanced_batches
from ci_esta.testing.timing_store import TimingHistory

MAX_REGEX_TESTS = 150
_PROFILE_NAME = re.compile(r"^[A-Za-z0-9_-]+$")


class NextestCase(BaseModel):
    """One matching test case reported by `cargo nextest list`."""

    model_config = ConfigDict(frozen=True)

    binary_id: str
    test_name: str


class NextestListResult(BaseModel):
    """Parsed output of `cargo nextest list --message-format json`."""

    model_config = ConfigDict(frozen=True)

    target_directory: Path
    cases: tuple[NextestCase, ...]
    binaries: tuple[str, ...]


class ShardSpec(JsonContract):
    """One duration-balanced nextest shard and its portable `--config-file`."""

    model_config = ConfigDict(frozen=True, alias_generator=to_camel, populate_by_name=True)

    shard_index: int
    profile_name: str
    config_path: str
    case_count: int
    estimated_seconds: float
    filterset: str
    target_files: list[str] = Field(default_factory=list)
    cases: list[tuple[str, str]] = Field(default_factory=list)


class ShardPlan(JsonContract):
    """Portable shard plan artifact emitted by `plan-cargo-shards` and validated by matrix shards."""

    model_config = ConfigDict(frozen=True, alias_generator=to_camel, populate_by_name=True)

    schema_version: Literal["ci-esta/cargo-shard-plan/v1"] = "ci-esta/cargo-shard-plan/v1"
    tested_sha: str = ""
    manifest_path: str = "Cargo.toml"
    profile: str = "default"
    cargo_args: list[str] = Field(default_factory=list)
    nextest_args: list[str] = Field(default_factory=list)
    archive_mode: bool = False
    total_shards: int
    listed_binaries: list[str] = Field(default_factory=list)
    empty_targets: list[str] = Field(default_factory=list)
    shards: list[ShardSpec] = Field(default_factory=list)


def parse_test_list(payload: str) -> NextestListResult:
    """Parse `cargo nextest list --message-format json`, trusting `filter-match.status == 'matches'`."""
    raw = json.loads(payload)
    build_meta = raw.get("rust-build-meta")
    if not isinstance(build_meta, dict) or not isinstance(build_meta.get("target-directory"), str):
        raise ValueError("cargo nextest list JSON is missing rust-build-meta.target-directory")
    target_dir = Path(build_meta["target-directory"])
    suites = raw.get("rust-suites")
    if not isinstance(suites, dict):
        raise ValueError("cargo nextest list JSON is missing rust-suites")

    cases: list[NextestCase] = []
    binaries: set[str] = set()
    for suite in suites.values():
        if not isinstance(suite, dict) or suite.get("status") != "listed":
            continue
        binary_id = str(suite.get("binary-id") or "")
        if not binary_id:
            continue
        binaries.add(binary_id)
        testcases = suite.get("testcases") or {}
        if not isinstance(testcases, dict):
            continue
        for test_name, meta in testcases.items():
            if not isinstance(meta, dict):
                continue
            match_info = meta.get("filter-match") or {}
            if isinstance(match_info, dict) and match_info.get("status") != "matches":
                continue
            cases.append(NextestCase(binary_id=binary_id, test_name=str(test_name)))

    cases.sort(key=lambda item: (item.binary_id, item.test_name))
    return NextestListResult(
        target_directory=target_dir,
        cases=tuple(cases),
        binaries=tuple(sorted(binaries)),
    )


def _read_nextest_config(workspace_root: Path) -> dict[str, object]:
    config_path = workspace_root / ".config" / "nextest.toml"
    if not config_path.is_file():
        return {}
    return tomllib.loads(config_path.read_text(encoding="utf-8"))


def _profile_chain(workspace_root: Path, inherits: str) -> list[dict[str, object]]:
    """Return `[profile.<inherits>]` sections from child to parent along the `inherits` chain."""
    config = _read_nextest_config(workspace_root)
    profiles = config.get("profile")
    if not isinstance(profiles, dict):
        return []
    chain: list[dict[str, object]] = []
    current: str | None = inherits
    seen: set[str] = set()
    while current is not None and current not in seen:
        seen.add(current)
        section = profiles.get(current)
        if isinstance(section, dict):
            chain.append(section)
            parent = section.get("inherits")
            if isinstance(parent, str) and parent.strip():
                current = parent.strip()
                continue
        current = "default" if current != "default" else None
    return chain


def _inherited_default_filter(workspace_root: Path, inherits: str) -> str | None:
    """Return the effective top-level `default-filter` inherited for `inherits`."""
    for section in _profile_chain(workspace_root, inherits):
        raw_filter = section.get("default-filter")
        if isinstance(raw_filter, str) and raw_filter.strip():
            return raw_filter.strip()
    return None


def _inherited_default_filter_overrides(workspace_root: Path, inherits: str) -> list[tuple[object, str]]:
    """Collect inherited `[[profile.*.overrides]]` entries that set `default-filter`."""
    found: list[tuple[object, str]] = []
    for section in _profile_chain(workspace_root, inherits):
        overrides = section.get("overrides")
        if not isinstance(overrides, list):
            continue
        for entry in overrides:
            if not isinstance(entry, dict):
                continue
            raw_filter = entry.get("default-filter")
            if isinstance(raw_filter, str) and raw_filter.strip():
                found.append((entry.get("platform"), raw_filter.strip()))
    return found


def _format_toml_platform(platform: object) -> str | None:
    if isinstance(platform, str):
        return f"platform = {json.dumps(platform)}"
    if isinstance(platform, dict):
        pairs = [f"{k} = {json.dumps(v)}" for k, v in platform.items() if isinstance(k, str) and isinstance(v, str)]
        if pairs:
            return f"platform = {{ {', '.join(pairs)} }}"
    return None


def resolve_junit_path(
    repo: Path,
    target_directory: Path,
    profile_name: str,
    junit_relpath: str = "junit.xml",
) -> Path:
    """Resolve `<store.dir>/<profile_name>/<junit_relpath>` per Invariant I2."""
    store_dir = target_directory / "nextest"
    config = _read_nextest_config(repo)
    store = config.get("store")
    if isinstance(store, dict) and isinstance(store.get("dir"), str) and store["dir"].strip():
        configured = Path(store["dir"])
        store_dir = configured if configured.is_absolute() else (repo / configured)
    return store_dir / profile_name / junit_relpath


def _escape_nextest_regex(name: str) -> str:
    """Escape regex metacharacters AND `/` as `\\/` for rstest/datatest names (Invariant I2)."""
    return re.escape(name).replace("/", r"\/")


def _escape_binary_id(binary_id: str) -> str:
    if any(ch in binary_id for ch in "\r\n\0)"):
        raise ValueError(f"Unsupported characters in nextest binary_id: {binary_id!r}")
    return binary_id


def build_filterset(
    cases: Sequence[NextestCase],
    *,
    full_binaries: Collection[str] = (),
) -> str:
    """Build a nextest filterset collapsing full binaries and chunking tests into <=150-name regexes."""
    full = set(full_binaries)
    clauses = [f"binary_id(={_escape_binary_id(binary_id)})" for binary_id in sorted(full)]
    grouped: dict[str, set[str]] = {}
    for case in cases:
        if case.binary_id not in full:
            grouped.setdefault(case.binary_id, set()).add(case.test_name)

    for binary_id in sorted(grouped):
        names = sorted(grouped[binary_id])
        regex_clauses = [
            f"test(/^(?:{'|'.join(_escape_nextest_regex(name) for name in names[offset:offset + MAX_REGEX_TESTS])})$/)"
            for offset in range(0, len(names), MAX_REGEX_TESTS)
        ]
        test_expr = regex_clauses[0] if len(regex_clauses) == 1 else f"({' | '.join(regex_clauses)})"
        clauses.append(f"(binary_id(={_escape_binary_id(binary_id)}) & {test_expr})")
    return " | ".join(clauses) if clauses else "none()"


def _validate_base_profile(workspace_root: Path, inherits: str) -> None:
    if inherits == "default":
        return
    config = _read_nextest_config(workspace_root)
    profiles = config.get("profile")
    if not isinstance(profiles, dict) or inherits not in profiles:
        raise ValueError(
            f"Nextest profile {inherits!r} is not defined in .config/nextest.toml; "
            f"define [profile.{inherits}] or pass profile='default'"
        )


def write_tool_config(
    path: Path,
    *,
    profile_name: str,
    inherits: str = "default",
    filterset: str | None = None,
    junit_relpath: str = "junit.xml",
    repo: Path | None = None,
) -> Path:
    """Write an ARG_MAX-safe `--config-file` TOML merging `.config/nextest.toml` (Invariant I2)."""
    if not _PROFILE_NAME.fullmatch(profile_name):
        raise ValueError(f"Invalid nextest profile name: {profile_name!r}")
    if not _PROFILE_NAME.fullmatch(inherits):
        raise ValueError(f"Invalid inherited nextest profile name: {inherits!r}")
    base_text = ""
    if repo is not None:
        _validate_base_profile(repo, inherits)
        repo_config = repo / ".config" / "nextest.toml"
        if repo_config.is_file():
            base_text = repo_config.read_text(encoding="utf-8").rstrip()

    lines = [
        f"[profile.{profile_name}]",
        f"inherits = {json.dumps(inherits)}",
    ]
    override_lines: list[str] = []
    if filterset is not None:
        effective_filter = filterset
        if repo is not None and filterset != "none()":
            inherited_filter = _inherited_default_filter(repo, inherits)
            if inherited_filter is not None:
                effective_filter = f"({inherited_filter}) & ({filterset})"
            # Mirror inherited platform `default-filter` overrides so child overrides take precedence
            # over parent overrides without losing platform exclusions or defeating sharding.
            inherited_overrides = _inherited_default_filter_overrides(repo, inherits)
            if inherited_overrides:
                for platform, ov_filter in inherited_overrides:
                    override_lines.append(f"[[profile.{profile_name}.overrides]]")
                    if (plat_line := _format_toml_platform(platform)) is not None:
                        override_lines.append(plat_line)
                    override_lines.append(f"default-filter = {json.dumps(f'({ov_filter}) & ({filterset})')}")
                override_lines.extend(
                    [
                        f"[[profile.{profile_name}.overrides]]",
                        'platform = "cfg(all())"',
                        f"default-filter = {json.dumps(effective_filter)}",
                    ]
                )
        lines.append(f"default-filter = {json.dumps(effective_filter)}")
    lines.extend(
        [
            "",
            f"[profile.{profile_name}.junit]",
            f"path = {json.dumps(junit_relpath)}",
            "store-success-output = false",
            "store-failure-output = true",
            "",
        ]
    )
    if override_lines:
        lines.extend([*override_lines, ""])
    rendered = f"{base_text}\n\n" + "\n".join(lines) if base_text else "\n".join(lines)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(rendered, encoding="utf-8")
    return path


def load_timing_costs(path: Path | None) -> dict[str, float]:
    """Load advisory timing hints from either `TimingHistory` JSON or a flat `{key: seconds}` map."""
    if path is None or not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if isinstance(raw, dict) and "observations" in raw:
        try:
            history = TimingHistory.model_validate(raw)
            return {node: obs.seconds for node, obs in history.observations.items()}
        except ValueError:
            return {}
    if isinstance(raw, dict):
        return {
            str(key): float(value)
            for key, value in raw.items()
            if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0
        }
    return {}


def plan_nextest_shards(
    cases: Sequence[NextestCase],
    binary_to_file: Mapping[str, str],
    shard_count: int,
    costs: Mapping[str, float],
    *,
    output_dir: Path,
    inherits: str = "default",
    repo: Path | None = None,
    junit_relpath: str = "junit.xml",
) -> list[ShardSpec]:
    """Balance nextest cases across shards on canonical `<target_file>::<test_name>` keys (Invariant I1)."""
    if shard_count < 1:
        raise ValueError("shard_count must be at least 1")

    key_to_case: dict[str, NextestCase] = {}
    file_case_counts: dict[str, int] = {}
    for case in cases:
        target_file = binary_to_file.get(case.binary_id)
        if target_file is None:
            raise ValueError(f"Unknown nextest binary_id {case.binary_id!r}; not present in Cargo workspace metadata")
        canonical_key = f"{target_file}::{case.test_name}"
        if canonical_key in key_to_case and key_to_case[canonical_key] != case:
            raise ValueError(f"Canonical test key collision for {canonical_key!r}")
        key_to_case[canonical_key] = case
        file_case_counts[target_file] = file_case_counts.get(target_file, 0) + 1

    sorted_keys = sorted(key_to_case)
    resolved_costs: dict[str, float] = {}
    for key in sorted_keys:
        if key in costs and math.isfinite(costs[key]) and costs[key] >= 0:
            resolved_costs[key] = float(costs[key])
        else:
            target_file = key.split("::", 1)[0]
            if target_file in costs and math.isfinite(costs[target_file]) and costs[target_file] >= 0:
                resolved_costs[key] = float(costs[target_file]) / file_case_counts[target_file]

    batches = balanced_batches(sorted_keys, shard_count, resolved_costs)
    default_cost = (sum(resolved_costs.values()) / len(resolved_costs) or 1.0) if resolved_costs else 1.0
    specs: list[ShardSpec] = []
    for index, batch_keys in enumerate(batches, start=1):
        shard_cases = [key_to_case[key] for key in batch_keys]
        profile_name = f"ci-esta-shard-{index}"
        filterset = build_filterset(shard_cases)
        config_name = f"shard-{index}.toml"
        write_tool_config(
            output_dir / config_name,
            profile_name=profile_name,
            inherits=inherits,
            filterset=filterset,
            junit_relpath=junit_relpath,
            repo=repo,
        )
        estimate = sum(resolved_costs.get(key, default_cost) for key in batch_keys) if batch_keys else 0.0
        target_files = sorted({binary_to_file[case.binary_id] for case in shard_cases})
        specs.append(
            ShardSpec(
                shard_index=index,
                profile_name=profile_name,
                config_path=config_name,
                case_count=len(shard_cases),
                estimated_seconds=round(estimate, 6),
                filterset=filterset,
                target_files=target_files,
                cases=[(case.binary_id, case.test_name) for case in shard_cases],
            )
        )
    return specs


def parse_nextest_junit(
    junit_path: Path,
) -> tuple[set[tuple[str, str]], list[tuple[str, str]], dict[tuple[str, str], float]] | None:
    """Parse one nextest JUnit XML report into `(observed, terminal_failures, durations)`."""
    root = parse_junit(junit_path)
    if root is None or local_name(root.tag) not in {"testsuite", "testsuites"}:
        return None
    observed: set[tuple[str, str]] = set()
    failures: list[tuple[str, str]] = []
    durations: dict[tuple[str, str], float] = {}
    for case in root.iter():
        if local_name(case.tag) != "testcase":
            continue
        binary_id = (case.get("classname") or "").strip()
        test_name = (case.get("name") or "").strip()
        if not binary_id or not test_name:
            continue
        key = (binary_id, test_name)
        observed.add(key)
        if is_terminal_failure(case):
            failures.append(key)
        raw_time = case.get("time")
        if raw_time is not None:
            try:
                seconds = float(raw_time)
            except ValueError:
                seconds = -1.0
            if math.isfinite(seconds) and seconds >= 0:
                durations[key] = seconds
    return observed, failures, durations


def nextest_failed_tests(junit_paths: Sequence[Path]) -> list[tuple[str, str]]:
    """Extract terminal failed `(binary_id, test_name)` pairs from nextest JUnit XML reports."""
    found: dict[tuple[str, str], None] = {}
    for path in junit_paths:
        parsed = parse_nextest_junit(path)
        if parsed is None:
            continue
        for failure in parsed[1]:
            found[failure] = None
    return list(found)
