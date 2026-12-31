"""Untrusted text, made safe to print."""

from __future__ import annotations


def printable(text: str, limit: int = 200, *, stand_in: str = "?") -> str:
    """One printable line of at most `limit` characters; `stand_in` replaces each character that does not print."""
    shown = "".join(char if char.isprintable() else stand_in for char in text[:limit + 1])
    return shown if len(shown) <= limit else shown[:limit - 3] + "..."
