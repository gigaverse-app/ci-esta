"""Read verified immutable checkout objects in the GitHub Git API wire shape.

This stdlib-only boundary is optional: no checkout, Python, or object means an
API fallback. It never fetches, reads working files, or decides evidence policy.
"""

import base64
import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable
from typing import TypedDict, TypeVar

T = TypeVar("T")

SHA_RE = re.compile(r"[0-9a-f]{40}")
HARDENED_GIT_ENV = {
    # The protocol whitelist also prevents older Git versions, which do not
    # understand GIT_NO_LAZY_FETCH, from contacting a promisor remote.
    "GIT_NO_LAZY_FETCH": "1",
    "GIT_ALLOW_PROTOCOL": "",
    "GIT_TERMINAL_PROMPT": "0",
}


class Commit(TypedDict):
    tree: dict[str, str]
    parents: list[dict[str, str]]


class Tree(TypedDict):
    tree: list[dict[str, str]]
    truncated: bool


class Blob(TypedDict):
    content: str
    encoding: str


def _parse_commit(raw: bytes) -> Commit:
    headers = raw.split(b"\n\n", 1)[0].decode("utf-8", errors="replace").splitlines()
    return {
        "tree": {"sha": headers[0].removeprefix("tree ")},
        "parents": [
            {"sha": line.removeprefix("parent ")}
            for line in headers
            if line.startswith("parent ")
        ],
    }


def _parse_tree(raw: bytes) -> Tree:
    entries: list[dict[str, str]] = []
    while raw:
        entry, rest = raw.split(b"\0", 1)
        mode, name = entry.split(b" ", 1)
        if len(rest) < 20:
            raise ValueError("Incomplete tree entry")
        mode_text = mode.decode("ascii").zfill(6)
        entry_type = "tree" if mode_text == "040000" else "commit" if mode_text == "160000" else "blob"
        entries.append(
            {
                "mode": mode_text,
                "type": entry_type,
                "sha": rest[:20].hex(),
                "path": name.decode("utf-8", errors="replace"),
            }
        )
        raw = rest[20:]
    return {"tree": entries, "truncated": False}


def _decode_verified(kind: str, sha: str, raw: bytes) -> Commit | Tree | Blob:
    if hashlib.sha1(f"{kind} {len(raw)}\0".encode() + raw).hexdigest() != sha:
        raise ValueError("Git content does not match its address")
    if kind == "blob":
        return {"content": base64.b64encode(raw).decode("ascii"), "encoding": "base64"}
    if kind == "commit":
        return _parse_commit(raw)
    return _parse_tree(raw)


def read_object(workspace: str, kind: str, sha: str) -> Commit | Tree | Blob:
    if kind not in {"commit", "tree", "blob"} or not SHA_RE.fullmatch(sha):
        raise ValueError("Expected an immutable Git object")
    result = subprocess.run(
        ["git", "--no-replace-objects", "-C", workspace, "cat-file", "--batch"],
        input=f"{sha}\n".encode(),
        capture_output=True,
        check=True,
        timeout=5,
        env={**os.environ, **HARDENED_GIT_ENV},
    ).stdout
    header, body = result.split(b"\n", 1)
    oid, actual_kind, size = header.decode("ascii").split()
    raw = body[:-1]
    if oid != sha or actual_kind != kind or len(raw) != int(size) or not body.endswith(b"\n"):
        raise ValueError("Missing or mismatched Git object")
    return _decode_verified(kind, sha, raw)


class _BatchObjectReader:
    """Verified local-only Git object reader over one `cat-file --batch` process."""

    def __init__(self, workspace: str) -> None:
        self._proc = subprocess.Popen(
            ["git", "--no-replace-objects", "-C", workspace, "cat-file", "--batch"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={**os.environ, **HARDENED_GIT_ENV},
        )
        self._cache: dict[tuple[str, str], Commit | Tree | None] = {}

    def __enter__(self) -> "_BatchObjectReader":
        return self

    def __exit__(self, *_: object) -> None:
        try:
            if self._proc.stdin:
                self._proc.stdin.close()
            if self._proc.stdout:
                self._proc.stdout.close()
            self._proc.wait(timeout=3)
        except (OSError, subprocess.SubprocessError):
            self._proc.kill()
            self._proc.wait()

    def _read_exact(self, size: int) -> bytes:
        assert self._proc.stdout is not None
        chunks: list[bytes] = []
        remaining = size
        while remaining > 0:
            chunk = self._proc.stdout.read(remaining)
            if not chunk:
                raise ValueError("Unexpected EOF from git cat-file")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def read(self, kind: str, sha: str) -> Commit | Tree | None:
        if kind not in {"commit", "tree"} or not SHA_RE.fullmatch(sha):
            return None
        key = (kind, sha)
        if key in self._cache:
            return self._cache[key]
        assert self._proc.stdin is not None and self._proc.stdout is not None
        self._proc.stdin.write(f"{sha}\n".encode("ascii"))
        self._proc.stdin.flush()
        header = self._proc.stdout.readline()
        if not header or not header.endswith(b"\n"):
            raise ValueError("Incomplete git cat-file header")
        parts = header[:-1].decode("ascii").split()
        if len(parts) != 3 or parts[0] != sha:
            self._cache[key] = None
            return None
        oid, actual_kind, size_text = parts
        size = int(size_text)
        body = self._read_exact(size + 1)
        if not body.endswith(b"\n"):
            raise ValueError("Missing trailing newline from git cat-file")
        if actual_kind != kind:
            self._cache[key] = None
            return None
        decoded = _decode_verified(kind, oid, body[:-1])
        assert "content" not in decoded
        self._cache[key] = decoded
        return decoded


BatchObjectReader = _BatchObjectReader


def _resolve_entries(
    reader: _BatchObjectReader, tree_sha: str, checked_paths: list[str]
) -> dict[str, tuple[str, str]] | None:
    entries: dict[str, tuple[str, str]] = {}
    for rel in checked_paths:
        current_tree = tree_sha
        found: dict[str, str] | None = None
        parts = rel.split("/")
        for index, part in enumerate(parts):
            tree_obj = reader.read("tree", current_tree)
            if tree_obj is None:
                return None
            assert "tree" in tree_obj
            found = next((item for item in tree_obj["tree"] if item["path"] == part), None)
            if found is None or (index < len(parts) - 1 and found["type"] != "tree"):
                found = None
                break
            current_tree = found["sha"]
        entries[rel] = (found["mode"], found["sha"]) if found is not None else ("-", "missing")
    return entries


def classify_commit_or_parent(
    reader: BatchObjectReader,
    sha: str,
    load_tree: Callable[[str], T | None],
    matches: Callable[[T], bool],
) -> str:
    """Classify a candidate commit (or its first parent for release-only pushes).

    Returns ``'match'``, ``'mismatch'``, or ``'unknown'``. A candidate is only marked
    ``'mismatch'`` when both the commit and its first parent (if any) are SHA-verified
    locally and fail ``matches(...)``.
    """
    if not SHA_RE.fullmatch(sha):
        return "unknown"
    commit = reader.read("commit", sha)
    if commit is None or "tree" not in commit:
        return "unknown"
    tree_data = load_tree(commit["tree"]["sha"])
    if tree_data is None:
        return "unknown"
    if matches(tree_data):
        return "match"
    parents = commit["parents"]
    if not parents:
        return "mismatch"
    parent_commit = reader.read("commit", parents[0]["sha"])
    if parent_commit is None or "tree" not in parent_commit:
        return "unknown"
    parent_data = load_tree(parent_commit["tree"]["sha"])
    if parent_data is None:
        return "unknown"
    return "match" if matches(parent_data) else "mismatch"


def match_inventory_candidates(
    workspace: str,
    target_sha: str,
    paths: list[str],
    ignore_paths: list[str],
    candidates: list[str],
) -> dict[str, str]:
    """Compare candidate commits (and their first parent for release-only pushes) locally.

    Returns 'match', 'mismatch', or 'unknown' per candidate SHA. A candidate is only marked
    'mismatch' when both the commit and its first parent (if any) are SHA-verified locally
    and both differ from target_sha on at least one non-ignored declared input path.
    """
    ignored = set(ignore_paths)
    unique_paths = sorted({p.rstrip("/") for p in paths if isinstance(p, str) and p.rstrip("/")})
    checked_paths = [p for p in unique_paths if p not in ignored]
    if not checked_paths or not SHA_RE.fullmatch(target_sha):
        return {sha: "unknown" for sha in candidates}

    with _BatchObjectReader(workspace) as reader:
        target_commit = reader.read("commit", target_sha)
        if target_commit is None or "tree" not in target_commit:
            return {sha: "unknown" for sha in candidates}
        target_entries = _resolve_entries(reader, target_commit["tree"]["sha"], checked_paths)
        if target_entries is None:
            return {sha: "unknown" for sha in candidates}

        def load_tree(tree_sha: str) -> dict[str, tuple[str, str]] | None:
            return _resolve_entries(reader, tree_sha, checked_paths)

        results: dict[str, str] = {}
        for sha in candidates:
            if sha not in results:
                results[sha] = classify_commit_or_parent(
                    reader, sha, load_tree, lambda entries: entries == target_entries
                )
        return results


if __name__ == "__main__":
    try:
        if len(sys.argv) == 3 and sys.argv[2] == "match-inventory":
            payload = json.loads(sys.stdin.read() or "{}")
            value: object = match_inventory_candidates(
                sys.argv[1],
                str(payload.get("target_sha", "")),
                list(payload.get("paths", [])),
                list(payload.get("ignore_paths", [])),
                list(payload.get("candidates", [])),
            )
        else:
            value = read_object(*sys.argv[1:])
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        value = None
    print(json.dumps(value))
