"""The portable pytest-selective declaration format, shared by language adapters."""

from __future__ import annotations

import hashlib
from collections import OrderedDict
from collections.abc import Collection, Mapping
from pathlib import Path

from selective_deps import dependency_edges, is_declaration

_EDGE_CACHE_MAX = 32
_edge_cache: OrderedDict[tuple[bytes, bytes], dict[str, frozenset[str]]] = OrderedDict()


def _files_key(files: Collection[str]) -> bytes:
    return hashlib.blake2b(
        "\0".join(sorted(set(files))).encode("utf-8", "surrogateescape"),
        digest_size=32,
    ).digest()


def _manifests_key(manifests: Mapping[str, bytes]) -> bytes:
    digest = hashlib.blake2b(digest_size=32)
    for path in sorted(manifests):
        content = manifests[path]
        digest.update(path.encode("utf-8", "surrogateescape"))
        digest.update(b"\0")
        digest.update(str(len(content)).encode("ascii"))
        digest.update(b"\0")
        digest.update(content)
        digest.update(b"\0")
    return digest.digest()


def clear_declared_edges_cache() -> None:
    """Clear the bounded in-process memo for resolved declaration edges."""
    _edge_cache.clear()


def cached_dependency_edges(
    manifests: Mapping[str, bytes],
    files: Collection[str],
    *,
    revision: str = "inputs",
) -> dict[str, set[str]]:
    """Resolve declaration edges with a bounded content-keyed memo across repeated calls."""
    key = (_files_key(files), _manifests_key(manifests))
    cached = _edge_cache.get(key)
    if cached is not None:
        _edge_cache.move_to_end(key)
        return {reader: set(inputs) for reader, inputs in cached.items()}
    edges = dependency_edges(manifests, files, revision=revision)
    _edge_cache[key] = {reader: frozenset(inputs) for reader, inputs in edges.items()}
    if len(_edge_cache) > _EDGE_CACHE_MAX:
        _edge_cache.popitem(last=False)
    return {reader: set(inputs) for reader, inputs in edges.items()}


def declared_edges(repo: Path, files: set[str]) -> dict[str, set[str]]:
    """Read declarations from the adapter's checked-out, tracked input snapshot."""
    manifests = {path: (repo / path).read_bytes() for path in files if is_declaration(path)}
    if not manifests:
        return {}
    return cached_dependency_edges(manifests, files, revision=str(repo))
