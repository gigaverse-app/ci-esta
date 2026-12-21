"""Recognize strict Release Please version-and-changelog transitions."""

import argparse
import ast
import io
import json
import re
import subprocess
import sys
import tokenize
import tomllib
from dataclasses import dataclass

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
SEMVER_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$")
SERVICE_KEY_RE = re.compile(r"^\.releases/([A-Za-z0-9][A-Za-z0-9._-]*)$")
SERVICE_FILE_RE = re.compile(r"^\.releases/([A-Za-z0-9][A-Za-z0-9._-]*)/(version\.txt|CHANGELOG\.md)$")
REGULAR_MODE = "100644"
ABSENT_MODE = "000000"
PYTHON_REQUIRED = frozenset({"pyproject.toml", "uv.lock", ".release-please-manifest.json"})
PYTHON_ALLOWED = PYTHON_REQUIRED | frozenset({"CHANGELOG.md"})
SIMPLE_ALLOWED = frozenset({".release-please-manifest.json", "CHANGELOG.md"})
VALID_PROFILES = frozenset({"python", "python-module", "simple", "services"})


@dataclass(frozen=True)
class DiffEntry:
    src_mode: str
    dst_mode: str
    src_sha: str
    dst_sha: str
    status: str
    path: str


def git(*args):
    return subprocess.check_output(["git", *args], text=True, stderr=subprocess.DEVNULL)


def _semver_key(version: object) -> tuple[int, int, int]:
    if not isinstance(version, str):
        raise ValueError("Version must be a string")
    match = SEMVER_RE.fullmatch(version)
    if not match:
        raise ValueError("Version must be canonical stable semver X.Y.Z")
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def _read_utf8_bytes(blob_sha: str) -> bytes:
    if not SHA_RE.fullmatch(blob_sha):
        raise ValueError("Invalid blob SHA")
    raw = subprocess.check_output(["git", "cat-file", "blob", blob_sha], stderr=subprocess.DEVNULL)
    if b"\x00" in raw:
        raise ValueError("Binary blob is not allowed")
    raw.decode("utf-8")
    return raw


def _read_utf8_blob(blob_sha: str) -> str:
    return _read_utf8_bytes(blob_sha).decode("utf-8")


def _validate_changelog_entry(entry: DiffEntry, *, allow_add: bool = False) -> bool:
    if entry.status == "M":
        if entry.src_mode != REGULAR_MODE or entry.dst_mode != REGULAR_MODE:
            return False
        _read_utf8_blob(entry.src_sha)
        _read_utf8_blob(entry.dst_sha)
        return True
    if allow_add and entry.status == "A":
        if entry.src_mode != ABSENT_MODE or entry.dst_mode != REGULAR_MODE:
            return False
        _read_utf8_blob(entry.dst_sha)
        return True
    return False


def _reject_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def _load_strict_json_object(text: str) -> dict[str, str]:
    data = json.loads(text, object_pairs_hook=_reject_duplicate_keys)
    if not isinstance(data, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()):
        raise ValueError("Release manifest must be a flat string-to-string JSON object")
    return data


def _diff_raw(base: str, head: str) -> list[DiffEntry]:
    raw = subprocess.check_output(
        ["git", "diff-tree", "-r", "--no-renames", "--raw", "-z", base, head],
        stderr=subprocess.DEVNULL,
    )
    if not raw:
        return []
    if not raw.endswith(b"\x00"):
        raise ValueError("Malformed git diff-tree output")
    tokens = raw[:-1].split(b"\x00")
    if len(tokens) % 2 != 0:
        raise ValueError("Malformed git diff-tree entry pair")
    entries: list[DiffEntry] = []
    for index in range(0, len(tokens), 2):
        meta = tokens[index].decode("utf-8")
        path = tokens[index + 1].decode("utf-8")
        if not meta.startswith(":"):
            raise ValueError("Unexpected git diff-tree header")
        parts = meta[1:].split(" ")
        if len(parts) != 5:
            raise ValueError("Unexpected git diff-tree metadata")
        src_mode, dst_mode, src_sha, dst_sha, status = parts
        entries.append(DiffEntry(src_mode, dst_mode, src_sha, dst_sha, status, path))
    return entries


def version_line(text, version):
    pattern = r'(?m)^(version\s*=\s*)"' + re.escape(version) + r'"(\s*(?:#.*)?)$'
    result, count = re.subn(pattern, r'\1"<project-version>"\2', text)
    if count != 1:
        raise ValueError("Unrecognized version assignment")
    return result


def project_text(text, version):
    parts = re.split(r"(?m)^(\[project\]\s*\n)", text)
    if len(parts) != 3:
        raise ValueError("Missing project section")
    section = re.split(r"(?m)(?=^\[)", parts[2], maxsplit=1)
    section[0] = version_line(section[0], version)
    return "".join(parts[:2]) + "".join(section)


def normalized_name(name):
    # This action runs with the runner's standard-library Python before project setup.
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?", name, re.ASCII | re.IGNORECASE):
        raise ValueError("Invalid Python distribution name")
    return re.sub(r"[-_.]+", "-", name).lower()


def lock_text(text, name, version):
    root_name = normalized_name(name)
    parts = re.split(r"(?m)(?=^\[\[package\]\])", text)
    found = 0
    for index, part in enumerate(parts[1:], 1):
        packages = tomllib.loads(part).get("package")
        if not isinstance(packages, list) or len(packages) != 1 or not isinstance(packages[0], dict):
            raise ValueError("Malformed lockfile package entry")
        package = packages[0]
        if normalized_name(package.get("name")) == root_name:
            if package.get("source") not in ({"editable": "."}, {"virtual": "."}) or package.get("version") != version:
                raise ValueError("Ambiguous root package")
            parts[index] = version_line(part, version)
            found += 1
    if found != 1:
        raise ValueError("Missing or duplicate root package")
    return "".join(parts)


def _verify_checkout(base: str, head: str, pr_head: str | None = None) -> bool:
    if not SHA_RE.fullmatch(base) or not SHA_RE.fullmatch(head) or base == head:
        return False
    if pr_head is not None and not SHA_RE.fullmatch(pr_head):
        return False
    # INVARIANT: HEAD must match the exact target commit and have no tracked working-tree edits.
    if git("rev-parse", "--verify", "HEAD").strip() != head:
        return False
    if git("status", "--porcelain", "--untracked-files=no").strip():
        return False
    git("merge-base", "--is-ancestor", base, head)
    if pr_head is not None:
        # INVARIANT: PR merge checkout must be an exact two-parent merge of (base, pr_head).
        parents = git("rev-list", "--parents", "-n", "1", head).strip().split()
        if parents != [head, base, pr_head]:
            return False
    return True


def _module_init_path(name: object) -> str:
    return f"src/{normalized_name(name).replace('-', '_')}/__init__.py"


def _binds_version_name(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id == "__version__" and isinstance(node.ctx, (ast.Store, ast.Del))
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler)):
        return node.name == "__version__"
    if isinstance(node, ast.alias):
        bound = node.asname if node.asname is not None else node.name.split(".", 1)[0]
        return bound == "__version__"
    if isinstance(node, (ast.MatchAs, ast.MatchStar)):
        return node.name == "__version__"
    if isinstance(node, ast.MatchMapping):
        return node.rest == "__version__"
    return False


def _top_level_version_literal(stmt: ast.stmt) -> tuple[ast.Name, ast.Constant] | None:
    if isinstance(stmt, ast.Assign):
        if len(stmt.targets) != 1 or not isinstance(stmt.targets[0], ast.Name):
            return None
        target = stmt.targets[0]
        value = stmt.value
    elif isinstance(stmt, ast.AnnAssign):
        if not stmt.simple or not isinstance(stmt.target, ast.Name) or stmt.value is None:
            return None
        target = stmt.target
        value = stmt.value
    else:
        return None
    if target.id != "__version__" or not isinstance(value, ast.Constant) or type(value.value) is not str:
        return None
    return target, value


def _module_init_bytes(raw: bytes, version: str) -> bytes:
    # INVARIANT: python-module __init__.py must be plain UTF-8 Python with a single top-level
    # __version__ plain string literal binding matching `version` and exact bytes everywhere else.
    if b"\x00" in raw or raw.startswith(b"\xef\xbb\xbf"):
        raise ValueError("Unsupported binary or BOM Python module")
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
    except SyntaxError as exc:
        raise ValueError("Invalid Python source encoding") from exc
    if encoding != "utf-8":
        raise ValueError("Python module must use UTF-8 encoding")
    try:
        tree = ast.parse(raw)
    except (SyntaxError, RecursionError) as exc:
        raise ValueError("Invalid Python syntax") from exc

    bindings = [node for node in ast.walk(tree) if _binds_version_name(node)]
    if len(bindings) != 1:
        raise ValueError("Expected exactly one __version__ binding")

    top_level_matches = [pair for stmt in tree.body if (pair := _top_level_version_literal(stmt)) is not None]
    if len(top_level_matches) != 1:
        raise ValueError("Expected a single top-level __version__ string literal assignment")
    target, value = top_level_matches[0]
    if target is not bindings[0] or value.value != version:
        raise ValueError("Top-level __version__ binding does not match expected version")
    if value.end_lineno is None or value.end_col_offset is None or value.lineno != value.end_lineno:
        raise ValueError("Version literal must be a single-line string literal")

    lines = raw.splitlines(keepends=True)
    line_offset = sum(len(line) for line in lines[: value.lineno - 1])
    start = line_offset + value.col_offset
    end = line_offset + value.end_col_offset
    literal_bytes = raw[start:end]
    if literal_bytes not in (f'"{version}"'.encode("ascii"), f"'{version}'".encode("ascii")):
        raise ValueError("Version literal must be a plain single- or double-quoted string")
    return raw[:start] + b'"<project-version>"' + raw[end:]


def _classify_python(changes: list[DiffEntry], *, require_module_init: bool = False) -> dict[str, object]:
    if not changes:
        return {"version_only": False}
    by_path: dict[str, DiffEntry] = {}
    extra_entries: list[DiffEntry] = []
    for entry in changes:
        if entry.status != "M" or entry.src_mode != REGULAR_MODE or entry.dst_mode != REGULAR_MODE:
            return {"version_only": False}
        if entry.path in PYTHON_ALLOWED:
            by_path[entry.path] = entry
        elif require_module_init:
            extra_entries.append(entry)
        else:
            return {"version_only": False}
    if not PYTHON_REQUIRED.issubset(by_path):
        return {"version_only": False}
    module_init_entry: DiffEntry | None = None
    if require_module_init:
        # INVARIANT: python-module requires exactly one modified regular module __init__.py
        # matching src/<normalized_root_name_with_underscores>/__init__.py.
        if len(extra_entries) != 1:
            return {"version_only": False}
        module_init_entry = extra_entries[0]
    if "CHANGELOG.md" in by_path and not _validate_changelog_entry(by_path["CHANGELOG.md"], allow_add=False):
        return {"version_only": False}
    values = []
    for is_head in (False, True):
        files = {
            name: _read_utf8_blob(by_path[name].dst_sha if is_head else by_path[name].src_sha)
            for name in PYTHON_REQUIRED
        }
        project = tomllib.loads(files["pyproject.toml"]).get("project")
        if not isinstance(project, dict):
            return {"version_only": False}
        version = project.get("version")
        semver = _semver_key(version)
        manifest = _load_strict_json_object(files[".release-please-manifest.json"])
        if manifest.get(".") != version:
            return {"version_only": False}
        manifest["."] = "<project-version>"
        module_init_normalized: bytes | None = None
        if module_init_entry is not None:
            if module_init_entry.path != _module_init_path(project.get("name")):
                return {"version_only": False}
            module_sha = module_init_entry.dst_sha if is_head else module_init_entry.src_sha
            module_init_normalized = _module_init_bytes(_read_utf8_bytes(module_sha), version)
        values.append((
            semver,
            version,
            project_text(files["pyproject.toml"], version),
            lock_text(files["uv.lock"], project.get("name"), version),
            manifest,
            module_init_normalized,
        ))
    old, new = values
    if new[0] <= old[0] or old[2:] != new[2:]:
        return {"version_only": False}
    return {"version_only": True, "version": new[1]}


def _classify_simple(changes: list[DiffEntry]) -> dict[str, object]:
    # INVARIANT: simple profile accepts only root .release-please-manifest.json (sole '.' key
    # strictly increasing in canonical stable semver) and optional M/A regular UTF-8 CHANGELOG.md.
    if not changes:
        return {"version_only": False}
    by_path: dict[str, DiffEntry] = {}
    for entry in changes:
        if entry.path not in SIMPLE_ALLOWED:
            return {"version_only": False}
        by_path[entry.path] = entry
    manifest_entry = by_path.get(".release-please-manifest.json")
    if (
        manifest_entry is None
        or manifest_entry.status != "M"
        or manifest_entry.src_mode != REGULAR_MODE
        or manifest_entry.dst_mode != REGULAR_MODE
    ):
        return {"version_only": False}
    if "CHANGELOG.md" in by_path and not _validate_changelog_entry(by_path["CHANGELOG.md"], allow_add=True):
        return {"version_only": False}
    base_manifest = _load_strict_json_object(_read_utf8_blob(manifest_entry.src_sha))
    head_manifest = _load_strict_json_object(_read_utf8_blob(manifest_entry.dst_sha))
    if set(base_manifest) != {"."} or set(head_manifest) != {"."}:
        return {"version_only": False}
    base_key = _semver_key(base_manifest["."])
    head_key = _semver_key(head_manifest["."])
    if head_key <= base_key:
        return {"version_only": False}
    return {"version_only": True, "version": head_manifest["."]}


def _classify_services(changes: list[DiffEntry]) -> dict[str, object]:
    if not changes:
        return {"version_only": False}
    by_path = {entry.path: entry for entry in changes}
    manifest_entry = by_path.get(".release-please-manifest.json")
    if (
        manifest_entry is None
        or manifest_entry.status != "M"
        or manifest_entry.src_mode != REGULAR_MODE
        or manifest_entry.dst_mode != REGULAR_MODE
    ):
        return {"version_only": False}
    base_manifest = _load_strict_json_object(_read_utf8_blob(manifest_entry.src_sha))
    head_manifest = _load_strict_json_object(_read_utf8_blob(manifest_entry.dst_sha))
    if not base_manifest or set(base_manifest) != set(head_manifest):
        return {"version_only": False}
    bumped: set[str] = set()
    for key, base_ver in base_manifest.items():
        match = SERVICE_KEY_RE.fullmatch(key)
        if not match or ".." in match.group(1):
            return {"version_only": False}
        head_ver = head_manifest[key]
        base_key = _semver_key(base_ver)
        head_key = _semver_key(head_ver)
        if head_key < base_key:
            return {"version_only": False}
        if head_key > base_key:
            bumped.add(key)
    if not bumped:
        return {"version_only": False}
    seen_versions: set[str] = set()
    for entry in changes:
        if entry.path == ".release-please-manifest.json":
            continue
        match = SERVICE_FILE_RE.fullmatch(entry.path)
        if not match or ".." in match.group(1):
            return {"version_only": False}
        service, filename = match.groups()
        key = f".releases/{service}"
        if key not in bumped:
            return {"version_only": False}
        if filename == "version.txt":
            if entry.status != "M" or entry.src_mode != REGULAR_MODE or entry.dst_mode != REGULAR_MODE:
                return {"version_only": False}
            base_text = _read_utf8_blob(entry.src_sha)
            head_text = _read_utf8_blob(entry.dst_sha)
            if base_text not in (base_manifest[key], f"{base_manifest[key]}\n"):
                return {"version_only": False}
            if head_text not in (head_manifest[key], f"{head_manifest[key]}\n"):
                return {"version_only": False}
            seen_versions.add(key)
        elif not _validate_changelog_entry(entry, allow_add=True):
            return {"version_only": False}
    if seen_versions != bumped:
        return {"version_only": False}
    return {"version_only": True, "versions": {key: head_manifest[key] for key in sorted(bumped)}}


def classify(base, head, *, profile="python", pr_head=None):
    if profile not in VALID_PROFILES:
        return {"version_only": False}
    if not _verify_checkout(base, head, pr_head=pr_head):
        return {"version_only": False}
    changes = _diff_raw(base, head)
    if profile == "python":
        return _classify_python(changes)
    if profile == "python-module":
        return _classify_python(changes, require_module_init=True)
    if profile == "simple":
        return _classify_simple(changes)
    return _classify_services(changes)


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(add_help=False, exit_on_error=False)
    parser.add_argument("base")
    parser.add_argument("head")
    parser.add_argument("--profile", default="python")
    parser.add_argument("--pr-head", default=None)
    return parser.parse_args(argv)


if __name__ == "__main__":
    try:
        parsed = _parse_args(sys.argv[1:])
        result = classify(parsed.base, parsed.head, profile=parsed.profile, pr_head=parsed.pr_head)
    except (
        argparse.ArgumentError,
        SystemExit,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        SyntaxError,
        RecursionError,
        UnicodeDecodeError,
        OSError,
        subprocess.CalledProcessError,
    ):
        result = {"version_only": False}
    print(json.dumps(result))
