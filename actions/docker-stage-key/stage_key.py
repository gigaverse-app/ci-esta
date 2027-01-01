#!/usr/bin/env python3
"""Compute a deterministic, stage-scoped SHA-256 cache key for Docker build stages.

Invariant:
    The cache key hashes ONLY:
    1. Dockerfile parser directives (`# syntax=...`, `# escape=...`, `# check=...`).
    2. The transitive stage closure of the requested target stages, resolved via
       `FROM`, `COPY --from=`, `ADD --from=`, and `RUN --mount=...,from=`.
    3. Global `ARG` instructions referenced by those included stages (transitively).
    4. Build-context files and symlinks referenced by `COPY`/`ADD` instructions
       (without `--from=`) inside those included stages, plus any caller-specified
       `extra-files`. Regular files include their executable mode bits
       (`stat().st_mode & 0o111`); symlinks hash `("symlink", os.readlink(path))`
       after verifying they do not escape the build context.

    Unrelated stages and unreferenced global `ARG`s are excluded, so edits outside
    the target stage closure preserve cache hits.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import sys
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

HASH_SCHEMA_VERSION = "docker-stage-key:v1"

_DIRECTIVE_RE = re.compile(r"^#\s*(syntax|escape|check)\s*=\s*(.+?)\s*$", re.IGNORECASE)
_FROM_RE = re.compile(r"^FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+(\S+))?\s*$", re.IGNORECASE)
_INSTRUCTION_RE = re.compile(r"^([A-Za-z]+)(?:\s+(.*))?$", re.DOTALL)
_FLAG_TOKEN_RE = re.compile(r"\s*(--\S+)")
_URL_RE = re.compile(r"^(?:https?|git)://|^git@", re.IGNORECASE)
_HEREDOC_TOKEN_RE = re.compile(
    r'^<<(-?)(?:"([^"\s]+)"|\'([^\'\s]+)\'|\\([A-Za-z_][A-Za-z0-9_]*)|([A-Za-z_][A-Za-z0-9_]*))'
)


@dataclass(frozen=True)
class Instruction:
    header: str
    raw: str


@dataclass(frozen=True)
class Stage:
    index: int
    name: str | None
    base_image: str
    instructions: tuple[Instruction, ...]


@dataclass(frozen=True)
class ParsedDockerfile:
    directives: tuple[str, ...]
    global_args: tuple[tuple[tuple[str, ...], str], ...]
    stages: tuple[Stage, ...]
    stages_by_name: dict[str, Stage]


@dataclass(frozen=True)
class ContextEntry:
    rel_path: str
    kind: str  # "file", "symlink", or "empty-dir"
    path: Path


class _Hasher(Protocol):
    def update(self, data: bytes, /) -> None: ...


def parse_item_list(raw: str) -> tuple[str, ...]:
    """Split a newline- or comma-separated input string into stripped non-empty items."""
    items: list[str] = []
    for line in raw.splitlines():
        for part in line.split(","):
            cleaned = part.strip()
            if cleaned:
                items.append(cleaned)
    return tuple(items)


def _parse_arg_names(rest: str) -> tuple[str, ...]:
    if not rest.strip():
        return ()
    return tuple(token.partition("=")[0] for token in shlex.split(rest) if token.partition("=")[0])


def _extract_heredocs(header: str) -> list[tuple[str, bool]]:
    """Extract `(delimiter, strip_leading_tabs)` specs from a Dockerfile instruction header.

    Only `RUN`, `COPY`, and `ADD` instructions in non-JSON form support heredocs.
    Scans outside single- and double-quoted strings so literal `<<EOF` inside
    shell quotes is not misidentified as a heredoc start.
    """
    inst_match = _INSTRUCTION_RE.match(header)
    if not inst_match:
        return []
    keyword = inst_match.group(1).upper()
    if keyword not in ("RUN", "COPY", "ADD"):
        return []
    rest = (inst_match.group(2) or "").lstrip()
    if not rest or rest.startswith("["):
        return []

    heredocs: list[tuple[str, bool]] = []
    in_single = False
    in_double = False
    escaped = False
    pos = 0
    length = len(rest)

    while pos < length:
        ch = rest[pos]
        if escaped:
            escaped = False
            pos += 1
            continue
        if ch == "\\" and not in_single:
            escaped = True
            pos += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            pos += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            pos += 1
            continue
        if not in_single and not in_double and ch == "<" and pos + 1 < length and rest[pos + 1] == "<":
            # Reject here-strings (`<<<`) and operators embedded inside a word (`foo<<BAR`).
            preceded_ok = pos == 0 or rest[pos - 1].isspace() or rest[pos - 1] in ";|&("
            not_herestring = pos + 2 >= length or rest[pos + 2] != "<"
            if preceded_ok and not_herestring:
                match = _HEREDOC_TOKEN_RE.match(rest[pos:])
                if match:
                    chomp = match.group(1) == "-"
                    delim = match.group(2) or match.group(3) or match.group(4) or match.group(5) or ""
                    end_pos = pos + match.end()
                    followed_ok = end_pos == length or rest[end_pos].isspace() or rest[end_pos] in ";|&)"
                    if delim and followed_ok:
                        heredocs.append((delim, chomp))
                        pos = end_pos
                        continue
        pos += 1

    return heredocs


def _extract_run_mounts(header_rest: str) -> tuple[list[str], list[str]]:
    """Return ``(from_stage_refs, bind_context_sources)`` from ``RUN --mount=...`` flags."""
    from_refs: list[str] = []
    bind_sources: list[str] = []
    pos = 0
    while True:
        match = _FLAG_TOKEN_RE.match(header_rest, pos)
        if not match:
            break
        token = match.group(1)
        pos = match.end()
        if not token.lower().startswith("--mount="):
            continue
        kv: dict[str, str] = {}
        for part in token[len("--mount=") :].split(","):
            key, sep, value = part.partition("=")
            if sep:
                kv[key.lower()] = value
        mount_from = kv.get("from", "")
        if mount_from:
            from_refs.append(mount_from)
        elif kv.get("type", "bind").lower() == "bind":
            source = kv.get("source") or kv.get("src") or ""
            if source:
                bind_sources.append(source)
    return from_refs, bind_sources


def _parse_copy_or_add(header_rest: str) -> tuple[str | None, list[str]]:
    """Return `(from_ref, context_sources)` for a `COPY` or `ADD` instruction header."""
    from_ref: str | None = None
    pos = 0
    while True:
        match = _FLAG_TOKEN_RE.match(header_rest, pos)
        if not match:
            break
        token = match.group(1)
        pos = match.end()
        if token.lower().startswith("--from="):
            from_ref = token[len("--from=") :]
    remainder = header_rest[pos:].strip()
    if from_ref is not None or not remainder:
        return from_ref, []
    if remainder.startswith("["):
        parsed_json = json.loads(remainder)
        if not isinstance(parsed_json, list):
            raise ValueError(f"Expected JSON array in COPY/ADD instruction: {header_rest!r}")
        args = [str(item) for item in parsed_json]
    else:
        args = shlex.split(remainder)
    if len(args) < 2:
        return None, []
    sources = [src for src in args[:-1] if not src.startswith("<<") and not _URL_RE.match(src)]
    return None, sources


def parse_dockerfile(text: str) -> ParsedDockerfile:
    lines = text.splitlines()
    directives: list[str] = []
    escape_char = "\\"
    idx = 0
    while idx < len(lines):
        directive_match = _DIRECTIVE_RE.match(lines[idx])
        if not directive_match:
            break
        key = directive_match.group(1).lower()
        value = directive_match.group(2)
        directives.append(f"{key}={value}")
        if key == "escape" and len(value) == 1:
            escape_char = value
        idx += 1

    instructions: list[Instruction] = []
    current_parts: list[str] = []
    line_idx = idx
    total_lines = len(lines)

    while line_idx < total_lines:
        raw_line = lines[line_idx]
        line_idx += 1
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        line = raw_line.lstrip() if not current_parts else raw_line
        trimmed_right = line.rstrip(" \t")
        if trimmed_right.endswith(escape_char):
            current_parts.append(trimmed_right[:-1])
            continue
        current_parts.append(line)
        header = "\n".join(current_parts)
        current_parts = []

        heredocs = _extract_heredocs(header)
        if not heredocs:
            instructions.append(Instruction(header=header, raw=header))
            continue

        body_lines: list[str] = []
        for delim, chomp in heredocs:
            closed = False
            while line_idx < total_lines:
                heredoc_line = lines[line_idx]
                line_idx += 1
                body_lines.append(heredoc_line)
                candidate = heredoc_line.lstrip("\t") if chomp else heredoc_line
                if candidate == delim:
                    closed = True
                    break
            if not closed:
                raise ValueError(f"Unterminated Dockerfile heredoc: {delim!r}")

        raw_instruction = "\n".join([header, *body_lines])
        instructions.append(Instruction(header=header, raw=raw_instruction))

    if current_parts:
        dangling = "\n".join(current_parts)
        instructions.append(Instruction(header=dangling, raw=dangling))

    global_args: list[tuple[tuple[str, ...], str]] = []
    stages: list[Stage] = []
    stages_by_name: dict[str, Stage] = {}
    current_header: tuple[str, str | None] | None = None
    current_body: list[Instruction] = []

    def flush_stage() -> None:
        if current_header is None:
            return
        base_image, stage_name = current_header
        stage = Stage(
            index=len(stages),
            name=stage_name,
            base_image=base_image,
            instructions=tuple(current_body),
        )
        stages.append(stage)
        if stage_name is not None:
            if stage_name in stages_by_name:
                raise ValueError(f"Duplicate Dockerfile stage name: {stage_name!r}")
            stages_by_name[stage_name] = stage

    for instruction in instructions:
        from_match = _FROM_RE.match(instruction.header)
        if from_match:
            flush_stage()
            base_image = from_match.group(1)
            raw_name = from_match.group(2)
            current_header = (base_image, raw_name.lower() if raw_name else None)
            current_body = [instruction]
            continue
        if current_header is None:
            inst_match = _INSTRUCTION_RE.match(instruction.header)
            if inst_match and inst_match.group(1).upper() == "ARG":
                global_args.append((_parse_arg_names(inst_match.group(2) or ""), instruction.raw))
            continue
        current_body.append(instruction)

    flush_stage()
    return ParsedDockerfile(
        directives=tuple(directives),
        global_args=tuple(global_args),
        stages=tuple(stages),
        stages_by_name=stages_by_name,
    )


def _resolve_stage_ref(parsed: ParsedDockerfile, ref: str) -> Stage | None:
    lowered = ref.lower()
    if lowered in parsed.stages_by_name:
        return parsed.stages_by_name[lowered]
    if ref.isdigit():
        stage_idx = int(ref)
        if 0 <= stage_idx < len(parsed.stages):
            return parsed.stages[stage_idx]
    return None


def _normalize_context_pattern(pattern: str, *, allow_leading_slash: bool) -> str:
    normalized = pattern.strip()
    if not normalized:
        raise ValueError("Empty build-context path is not allowed")
    if allow_leading_slash:
        while normalized.startswith("./"):
            normalized = normalized[2:]
        normalized = normalized.lstrip("/")
    else:
        while normalized.startswith("./"):
            normalized = normalized[2:]
    return normalized or "."


def _ensure_within_context(context_root: Path, candidate: Path, original: str) -> None:
    """Verify a lexical path and its resolved parent stay inside `context_root`."""
    lexical = Path(os.path.normpath(os.path.join(str(context_root), str(candidate))))
    if not lexical.is_relative_to(context_root):
        raise ValueError(f"Path escapes build context: {original!r}")
    if lexical != context_root:
        parent_resolved = lexical.parent.resolve(strict=False)
        if not parent_resolved.is_relative_to(context_root):
            raise ValueError(f"Path escapes build context via parent symlink: {original!r}")


def _validate_symlink_within_context(context_root: Path, link_path: Path, original: str) -> str:
    """Return `os.readlink(link_path)` after verifying the symlink cannot escape `context_root`."""
    link_target = os.readlink(link_path)
    if os.path.isabs(link_target):
        target_lexical = Path(os.path.normpath(link_target))
        target_resolved = Path(link_target).resolve(strict=False)
        if not target_lexical.is_relative_to(context_root) or not target_resolved.is_relative_to(context_root):
            raise ValueError(f"Symlink escapes build context: {original!r} -> {link_target!r}")
    else:
        parent_resolved = link_path.parent.resolve(strict=False)
        target_lexical = Path(os.path.normpath(os.path.join(str(parent_resolved), link_target)))
        target_resolved = link_path.resolve(strict=False)
        if not target_lexical.is_relative_to(context_root) or not target_resolved.is_relative_to(context_root):
            raise ValueError(f"Symlink escapes build context: {original!r} -> {link_target!r}")
    return link_target


def _load_dockerignore_rules(context_root: Path, dockerfile_path: Path) -> list[tuple[bool, str]]:
    """Load Dockerignore rules from `<dockerfile>.dockerignore` or `<context>/.dockerignore`."""
    candidates = [Path(f"{dockerfile_path}.dockerignore"), context_root / ".dockerignore"]
    ignore_file = next((path for path in candidates if path.is_file()), None)
    if ignore_file is None:
        return []
    rules: list[tuple[bool, str]] = []
    for raw_line in ignore_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        pattern = (line[1:] if negated else line).strip().lstrip("/").rstrip("/")
        if pattern:
            rules.append((negated, pattern))
    return rules


def _is_dockerignored(rel_posix: str, rules: list[tuple[bool, str]]) -> bool:
    """Evaluate ordered Dockerignore patterns (last matching rule wins)."""
    if not rules:
        return False
    import fnmatch

    ignored = False
    for negated, pattern in rules:
        matched = (
            rel_posix == pattern
            or rel_posix.startswith(f"{pattern}/")
            or fnmatch.fnmatchcase(rel_posix, pattern)
            or fnmatch.fnmatchcase(rel_posix, f"{pattern}/*")
            or ("/" not in pattern and fnmatch.fnmatchcase(rel_posix.rsplit("/", 1)[-1], pattern))
        )
        if matched:
            ignored = not negated
    return ignored


def _collect_context_path(
    context_root: Path,
    candidate: Path,
    original: str,
    collected: dict[str, ContextEntry],
    ignore_rules: list[tuple[bool, str]] | None = None,
) -> bool:
    """Collect a single candidate file, symlink, or directory tree without following symlinks."""
    _ensure_within_context(context_root, candidate, original)
    rules = ignore_rules or []

    if candidate.is_symlink():
        rel = candidate.relative_to(context_root).as_posix()
        if _is_dockerignored(rel, rules):
            return True
        _validate_symlink_within_context(context_root, candidate, original)
        collected[rel] = ContextEntry(rel_path=rel, kind="symlink", path=candidate)
        return True

    if not candidate.exists():
        return False

    resolved = candidate.resolve()
    if not resolved.is_relative_to(context_root):
        raise ValueError(f"Path escapes build context: {original!r}")

    if resolved.is_dir():
        found_in_dir = False
        has_negation = any(negated for negated, _ in rules)
        for dirpath, dirnames, filenames in os.walk(resolved, followlinks=False):
            current_dir = Path(dirpath)
            # Check symlinked subdirectories before os.walk skips them.
            non_symlink_dirs: list[str] = []
            for dname in sorted(dirnames):
                child = current_dir / dname
                rel = child.relative_to(context_root).as_posix()
                if not has_negation and _is_dockerignored(rel, rules):
                    continue
                if child.is_symlink():
                    if _is_dockerignored(rel, rules):
                        continue
                    _validate_symlink_within_context(context_root, child, original)
                    collected[rel] = ContextEntry(rel_path=rel, kind="symlink", path=child)
                    found_in_dir = True
                else:
                    non_symlink_dirs.append(dname)
            dirnames[:] = non_symlink_dirs

            for fname in sorted(filenames):
                child = current_dir / fname
                rel = child.relative_to(context_root).as_posix()
                if _is_dockerignored(rel, rules):
                    continue
                if child.is_symlink():
                    _validate_symlink_within_context(context_root, child, original)
                    collected[rel] = ContextEntry(rel_path=rel, kind="symlink", path=child)
                    found_in_dir = True
                elif child.is_file():
                    collected[rel] = ContextEntry(rel_path=rel, kind="file", path=child)
                    found_in_dir = True
        if not found_in_dir:
            rel = resolved.relative_to(context_root).as_posix()
            collected[rel] = ContextEntry(rel_path=rel, kind="empty-dir", path=resolved)
        return True

    if resolved.is_file():
        rel = resolved.relative_to(context_root).as_posix()
        if not _is_dockerignored(rel, rules):
            collected[rel] = ContextEntry(rel_path=rel, kind="file", path=resolved)
        return True

    return False


def _resolve_context_entries(
    context_dir: Path,
    source_patterns: list[tuple[str, bool]],
    *,
    ignore_rules: list[tuple[bool, str]] | None = None,
) -> list[ContextEntry]:
    """Resolve `(pattern, allow_leading_slash)` entries inside `context_dir`."""
    context_root = context_dir.resolve()
    collected: dict[str, ContextEntry] = {}

    for pattern, allow_leading_slash in sorted(set(source_patterns)):
        normalized = _normalize_context_pattern(pattern, allow_leading_slash=allow_leading_slash)
        if not allow_leading_slash and os.path.isabs(normalized):
            abs_candidate = Path(os.path.normpath(normalized))
            if not abs_candidate.is_relative_to(context_root):
                raise ValueError(f"Path escapes build context: {pattern!r}")
            normalized = abs_candidate.relative_to(context_root).as_posix()

        lexical_check = Path(os.path.normpath(os.path.join(str(context_root), normalized)))
        if not lexical_check.is_relative_to(context_root):
            raise ValueError(f"Path escapes build context: {pattern!r}")

        if any(char in normalized for char in "*?["):
            rel_glob = lexical_check.relative_to(context_root).as_posix()
            matches = sorted(context_root.glob(rel_glob))
        else:
            matches = [lexical_check]

        matched_any = False
        for candidate in matches:
            if _collect_context_path(context_root, candidate, pattern, collected, ignore_rules):
                matched_any = True
        if not matched_any:
            raise FileNotFoundError(f"Build-context input not found: {pattern!r}")

    return [collected[rel] for rel in sorted(collected)]


def _select_referenced_global_args(
    parsed: ParsedDockerfile,
    included_stages: list[Stage],
) -> list[str]:
    stage_text = "\n".join(inst.raw for stage in included_stages for inst in stage.instructions)
    redeclared_args: set[str] = set()
    for stage in included_stages:
        for instruction in stage.instructions[1:]:
            inst_match = _INSTRUCTION_RE.match(instruction.header)
            if inst_match and inst_match.group(1).upper() == "ARG":
                redeclared_args.update(_parse_arg_names(inst_match.group(2) or ""))

    selected_indices: set[int] = set()
    search_corpus = stage_text
    changed = True
    while changed:
        changed = False
        for idx, (names, instruction_raw) in enumerate(parsed.global_args):
            if idx in selected_indices:
                continue
            if any(
                name in redeclared_args or re.search(rf"\$\{{?{re.escape(name)}\b", search_corpus)
                for name in names
            ):
                selected_indices.add(idx)
                search_corpus = f"{search_corpus}\n{instruction_raw}"
                changed = True
    return [parsed.global_args[idx][1] for idx in sorted(selected_indices)]


def _update_record(hasher: _Hasher, label: str, payload: bytes) -> None:
    hasher.update(f"{label}\0{len(payload)}\0".encode())
    hasher.update(payload)


def compute_stage_key(
    dockerfile_path: Path,
    context_dir: Path,
    targets: tuple[str, ...],
    extra_files: tuple[str, ...] = (),
) -> str:
    """Return the 64-character lowercase hex SHA-256 hash for the requested stage closure."""
    cleaned_targets = tuple(target.strip() for target in targets if target.strip())
    if not cleaned_targets:
        raise ValueError("At least one Dockerfile target stage is required")

    parsed = parse_dockerfile(dockerfile_path.read_text(encoding="utf-8"))
    missing = [target for target in cleaned_targets if target.lower() not in parsed.stages_by_name]
    if missing:
        raise ValueError(f"Dockerfile is missing required target stage(s): {', '.join(missing)}")

    # Build the transitive closure of ONLY the requested target stages.
    included: dict[int, Stage] = {}
    queue: deque[Stage] = deque(parsed.stages_by_name[target.lower()] for target in cleaned_targets)
    context_patterns: list[tuple[str, bool]] = [(extra, False) for extra in extra_files if extra.strip()]

    while queue:
        stage = queue.popleft()
        if stage.index in included:
            continue
        included[stage.index] = stage

        base_stage = _resolve_stage_ref(parsed, stage.base_image)
        if base_stage is not None and base_stage.index not in included:
            queue.append(base_stage)

        for instruction in stage.instructions[1:]:
            inst_match = _INSTRUCTION_RE.match(instruction.header)
            if not inst_match:
                continue
            keyword = inst_match.group(1).upper()
            rest = inst_match.group(2) or ""
            if keyword in ("COPY", "ADD"):
                from_ref, sources = _parse_copy_or_add(rest)
                if from_ref is not None:
                    dep_stage = _resolve_stage_ref(parsed, from_ref)
                    if dep_stage is not None and dep_stage.index not in included:
                        queue.append(dep_stage)
                else:
                    context_patterns.extend((src, True) for src in sources)
            elif keyword == "RUN":
                mount_froms, bind_sources = _extract_run_mounts(rest)
                for from_ref in mount_froms:
                    dep_stage = _resolve_stage_ref(parsed, from_ref)
                    if dep_stage is not None and dep_stage.index not in included:
                        queue.append(dep_stage)
                context_patterns.extend((src, True) for src in bind_sources)

    ordered_stages = sorted(
        included.values(),
        key=lambda stage: (stage.name or f"#{stage.index}", stage.index),
    )
    referenced_args = _select_referenced_global_args(parsed, ordered_stages)
    ignore_rules = _load_dockerignore_rules(context_dir.resolve(), dockerfile_path)
    context_entries = _resolve_context_entries(context_dir, context_patterns, ignore_rules=ignore_rules)

    hasher = hashlib.sha256()
    _update_record(hasher, "schema", HASH_SCHEMA_VERSION.encode())
    for target in sorted({target.lower() for target in cleaned_targets}):
        _update_record(hasher, "target", target.encode())
    for directive in parsed.directives:
        _update_record(hasher, "directive", directive.encode())
    for arg_line in referenced_args:
        _update_record(hasher, "global-arg", arg_line.encode())
    for stage in ordered_stages:
        stage_id = stage.name or f"#{stage.index}"
        stage_body = "\n".join(inst.raw for inst in stage.instructions)
        _update_record(hasher, f"stage:{stage_id}", stage_body.encode())
    for entry in context_entries:
        if entry.kind == "symlink":
            link_target = os.readlink(entry.path)
            payload = json.dumps(["symlink", link_target]).encode("utf-8")
            _update_record(hasher, f"symlink:{entry.rel_path}", payload)
        elif entry.kind == "empty-dir":
            _update_record(hasher, f"empty-dir:{entry.rel_path}", b"")
        else:
            exec_bits = entry.path.stat().st_mode & 0o111
            _update_record(hasher, f"file:{entry.rel_path}:mode", f"{exec_bits:03o}".encode())
            _update_record(hasher, f"file:{entry.rel_path}:content", entry.path.read_bytes())

    return hasher.hexdigest()


def format_cache_key(digest: str, prefix: str = "") -> str:
    cleaned_prefix = prefix.strip()
    if "\n" in cleaned_prefix or "\r" in cleaned_prefix:
        raise ValueError("Cache key prefix must be single-line")
    return f"{cleaned_prefix}-{digest}" if cleaned_prefix else digest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compute a stage-scoped SHA-256 cache key for a Dockerfile.")
    parser.add_argument("--dockerfile", type=Path, default=Path("Dockerfile"))
    parser.add_argument("--context", type=Path, default=Path("."))
    parser.add_argument(
        "--target",
        action="append",
        dest="targets",
        default=[],
        help="Target stage to include (repeatable; also accepts comma- or newline-separated values).",
    )
    parser.add_argument(
        "--extra-file",
        action="append",
        dest="extra_files",
        default=[],
        help="Extra build-context file to include in the hash (repeatable; also accepts comma- or newline-separated values).",
    )
    parser.add_argument("--prefix", default="", help="Optional prefix for the formatted cache key.")
    parser.add_argument(
        "--github-output",
        type=Path,
        default=None,
        help="Optional path to append GitHub Actions outputs (hash and key).",
    )
    parser.add_argument(
        "--from-env",
        action="store_true",
        help="Read inputs from STAGE_KEY_* environment variables and write to GITHUB_OUTPUT when set.",
    )
    args = parser.parse_args(argv)

    if args.from_env:
        dockerfile = Path(os.environ.get("STAGE_KEY_DOCKERFILE") or "Dockerfile")
        context = Path(os.environ.get("STAGE_KEY_CONTEXT") or ".")
        targets = parse_item_list(os.environ.get("STAGE_KEY_TARGETS", ""))
        extra_files = parse_item_list(os.environ.get("STAGE_KEY_EXTRA_FILES", ""))
        prefix = os.environ.get("STAGE_KEY_PREFIX", "")
        gh_out_raw = os.environ.get("GITHUB_OUTPUT", "")
        github_output = Path(gh_out_raw) if gh_out_raw else args.github_output
    else:
        dockerfile = args.dockerfile
        context = args.context
        targets = tuple(item for raw in args.targets for item in parse_item_list(raw))
        extra_files = tuple(item for raw in args.extra_files for item in parse_item_list(raw))
        prefix = args.prefix
        gh_out_raw = os.environ.get("GITHUB_OUTPUT", "")
        github_output = args.github_output or (Path(gh_out_raw) if gh_out_raw else None)

    try:
        digest = compute_stage_key(dockerfile, context, targets, extra_files=extra_files)
        key = format_cache_key(digest, prefix=prefix)
    except (OSError, ValueError) as error:
        print(f"docker-stage-key: {error}", file=sys.stderr)
        return 1

    if github_output is not None:
        with github_output.open("a", encoding="utf-8") as handle:
            handle.write(f"hash={digest}\nkey={key}\n")

    print(key)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
