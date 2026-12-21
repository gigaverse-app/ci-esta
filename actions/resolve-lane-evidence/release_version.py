"""Recognize strict Release Please version-and-changelog transitions."""

import argparse
import json
import re
import subprocess
import sys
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


def _read_utf8_blob(blob_sha: str) -> str:
    if not SHA_RE.fullmatch(blob_sha):
        raise ValueError("Invalid blob SHA")
    raw = subprocess.check_output(["git", "cat-file", "blob", blob_sha], stderr=subprocess.DEVNULL)
    if b"\x00" in raw:
        raise ValueError("Binary blob is not allowed")
    return raw.decode("utf-8")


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


def _classify_python(changes: list[DiffEntry]) -> dict[str, object]:
    if not changes:
        return {"version_only": False}
    by_path: dict[str, DiffEntry] = {}
    for entry in changes:
        if entry.path not in PYTHON_ALLOWED or entry.status != "M":
            return {"version_only": False}
        if entry.src_mode != REGULAR_MODE or entry.dst_mode != REGULAR_MODE:
            return {"version_only": False}
        by_path[entry.path] = entry
    if not PYTHON_REQUIRED.issubset(by_path):
        return {"version_only": False}
    if "CHANGELOG.md" in by_path:
        changelog = by_path["CHANGELOG.md"]
        _read_utf8_blob(changelog.src_sha)
        _read_utf8_blob(changelog.dst_sha)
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
        values.append((
            semver,
            version,
            project_text(files["pyproject.toml"], version),
            lock_text(files["uv.lock"], project.get("name"), version),
            manifest,
        ))
    old, new = values
    if new[0] <= old[0] or old[2:] != new[2:]:
        return {"version_only": False}
    return {"version_only": True, "version": new[1]}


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
        else:
            if entry.status == "M":
                if entry.src_mode != REGULAR_MODE or entry.dst_mode != REGULAR_MODE:
                    return {"version_only": False}
                _read_utf8_blob(entry.src_sha)
                _read_utf8_blob(entry.dst_sha)
            elif entry.status == "A":
                if entry.src_mode != ABSENT_MODE or entry.dst_mode != REGULAR_MODE:
                    return {"version_only": False}
                _read_utf8_blob(entry.dst_sha)
            else:
                return {"version_only": False}
    if seen_versions != bumped:
        return {"version_only": False}
    return {"version_only": True, "versions": {key: head_manifest[key] for key in sorted(bumped)}}


def classify(base, head, *, profile="python", pr_head=None):
    if profile not in {"python", "services"}:
        return {"version_only": False}
    if not _verify_checkout(base, head, pr_head=pr_head):
        return {"version_only": False}
    changes = _diff_raw(base, head)
    if profile == "python":
        return _classify_python(changes)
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
        UnicodeDecodeError,
        OSError,
        subprocess.CalledProcessError,
    ):
        result = {"version_only": False}
    print(json.dumps(result))
