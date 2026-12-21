"""
Tiny evaluator for the GitHub Actions ``if:`` expression subset our
workflows use.

Workflow `if:` conditions are decision logic. Asserting their exact *string*
makes tests fragile: any behavior-preserving rewrite (reordering an `||`,
adding a guard, reformatting) breaks the test without any change in what the
workflow actually does. Instead, evaluate the expression against synthetic
event payloads and assert the *decision* — "does this job run when a PR is
synchronized while carrying a perf label?" — which is the real invariant.

Supports only what the workflows use: string literals, `true`/`false`/`null`,
context paths (incl. the ``labels.*.name`` object-filter and postfix ``.field``
on call results), unary ``!``, ``==`` ``!=`` ``&&`` ``||`` (with short-circuit
evaluation), parentheses, ``contains(seq, item)``, ``fromJSON``/``toJSON``, and
status functions ``always()``, ``success()``, ``failure()``, and
``cancelled()``. Built-in function names are case-insensitive. Missing context
paths resolve to ``None`` (GitHub's ``null``).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

Context = dict[str, Any]
_STATUS_FUNCTIONS = frozenset({"always", "success", "failure", "cancelled"})

_TOKEN = re.compile(
    r"""
      \s+                         # whitespace (skipped)
    | (?P<str>'(?:''|[^'])*')     # 'single-quoted string' (with '' escapes)
    | (?P<op>==|!=|&&|\|\|)       # binary operators
    | (?P<bang>!)                 # unary negation
    | (?P<number>-?\d+(?:\.\d+)?) # decimal literals
    | (?P<punc>[(),])             # parens / comma
    | (?P<dot>\.)                 # postfix property separator
    | (?P<name>[A-Za-z_][\w.*\-]*)  # path / function / true / false
    """,
    re.VERBOSE,
)

_MISSING = object()


def _tokenize(expr: str) -> list[tuple[str, str]]:
    tokens: list[tuple[str, str]] = []
    pos = 0
    while pos < len(expr):
        m = _TOKEN.match(expr, pos)
        if not m:
            raise ValueError(f"cannot tokenize at {expr[pos:]!r}")
        pos = m.end()
        kind = m.lastgroup
        if kind is None:  # whitespace
            continue
        tokens.append((kind, m.group()))
    tokens.append(("end", ""))
    return tokens


def _resolve_from(path: str, root: object) -> object:
    """Walk a dotted path from ``root``; ``*`` maps the rest over a list."""

    def walk(parts: list[str], val: object) -> object:
        if not parts:
            return val
        head, rest = parts[0], parts[1:]
        if head == "*":
            if not isinstance(val, list):
                return None
            return [walk(rest, item) for item in val]
        if isinstance(val, Mapping):
            return walk(rest, val.get(head, _MISSING) if head in val else None)
        return None

    return walk(path.split("."), root)


def _resolve(path: str, ctx: Mapping[str, Any]) -> object:
    """Walk a dotted context path; ``*`` maps the rest over a list."""
    return _resolve_from(path, ctx)


class _Parser:
    def __init__(self, tokens: list[tuple[str, str]]) -> None:
        self.tokens = tokens
        self.i = 0
        self.ctx: Mapping[str, Any] = {}
        self._evaluating = True

    def peek(self) -> tuple[str, str]:
        return self.tokens[self.i]

    def next(self) -> tuple[str, str]:
        tok = self.tokens[self.i]
        self.i += 1
        return tok

    def expect(self, value: str) -> None:
        _kind, text = self.next()
        if text != value:
            raise ValueError(f"expected {value!r}, got {text!r}")

    # or := and ('||' and)*
    #
    # GitHub's `&&`/`||` return the OPERAND, not a boolean — which is what
    # makes `cond && 'a' || 'b'` the ternary every `environment:` mapping is
    # written with. Coercing to bool here would collapse those to True/False
    # and make value-producing expressions unevaluable; `evaluate()` still
    # coerces at the end, so boolean `if:` callers are unaffected. Short-circuiting
    # still parses the skipped branch so syntax errors are never hidden, while
    # avoiding crashes on guarded calls such as `x != '' && fromJson(x).flag`.
    def parse_or(self) -> object:
        val = self.parse_and()
        while self.peek()[1] == "||":
            self.next()
            prev = self._evaluating
            if prev and bool(val):
                self._evaluating = False
            try:
                rhs = self.parse_and()
            finally:
                self._evaluating = prev
            if self._evaluating:
                val = val if bool(val) else rhs
        return val

    # and := cmp ('&&' cmp)*
    def parse_and(self) -> object:
        val = self.parse_cmp()
        while self.peek()[1] == "&&":
            self.next()
            prev = self._evaluating
            if prev and not bool(val):
                self._evaluating = False
            try:
                rhs = self.parse_cmp()
            finally:
                self._evaluating = prev
            if self._evaluating:
                val = rhs if bool(val) else val
        return val

    # cmp := unary (('==' | '!=') unary)?
    def parse_cmp(self) -> object:
        lhs = self.parse_unary()
        if self.peek()[1] in ("==", "!="):
            op = self.next()[1]
            rhs = self.parse_unary()
            if not self._evaluating:
                return False
            return (lhs == rhs) if op == "==" else (lhs != rhs)
        return lhs

    # unary := '!' unary | postfix
    def parse_unary(self) -> object:
        if self.peek()[0] == "bang":
            self.next()
            inner = self.parse_unary()
            return False if not self._evaluating else not bool(inner)
        return self.parse_postfix()

    # postfix := primary ('.' name)*
    def parse_postfix(self) -> object:
        val = self.parse_primary()
        while self.peek()[0] == "dot":
            self.next()
            kind, field = self.next()
            if kind != "name":
                raise ValueError(f"expected property name after '.', got {field!r}")
            if self._evaluating:
                val = _resolve_from(field, val)
        return val

    def parse_primary(self) -> object:
        kind, text = self.next()
        if text == "(":
            val = self.parse_or()
            self.expect(")")
            return val
        if kind == "str":
            return text[1:-1].replace("''", "'")
        if kind == "number":
            return float(text) if "." in text else int(text)
        if kind == "name":
            if text == "true":
                return True
            if text == "false":
                return False
            if text == "null" and self.peek()[1] != "(":
                return None
            if self.peek()[1] == "(":
                func = text.lower()
                if func == "always":
                    self.expect("(")
                    self.expect(")")
                    return True
                if func == "cancelled":
                    self.expect("(")
                    self.expect(")")
                    return bool(self.ctx.get("cancelled", False))
                if func == "success":
                    self.expect("(")
                    self.expect(")")
                    if "success" in self.ctx:
                        return bool(self.ctx["success"])
                    return not bool(self.ctx.get("cancelled", False))
                if func == "failure":
                    self.expect("(")
                    self.expect(")")
                    return bool(self.ctx.get("failure", False))
                if func in {"tojson", "fromjson"}:
                    self.expect("(")
                    value = self.parse_or()
                    self.expect(")")
                    if not self._evaluating:
                        return None
                    return json.dumps(value) if func == "tojson" else json.loads(value)
                if func == "contains":
                    self.expect("(")
                    seq = self.parse_or()
                    self.expect(",")
                    item = self.parse_or()
                    self.expect(")")
                    if not self._evaluating:
                        return False
                    if isinstance(seq, str):
                        assert isinstance(item, str)
                        return item in seq
                    if isinstance(seq, list):
                        return item in seq
                    return False
            return _resolve(text, self.ctx) if self._evaluating else None
        raise ValueError(f"unexpected token {text!r}")

    def run(self, ctx: Mapping[str, Any]) -> object:
        self.ctx = ctx
        val = self.parse_or()
        if self.peek()[0] != "end":
            raise ValueError(f"trailing tokens from {self.peek()!r}")
        return val


def unwrap_expression(expr: str) -> str:
    """Remove an optional GitHub expression wrapper and surrounding whitespace."""
    stripped = expr.strip()
    if stripped.startswith("${{") and stripped.endswith("}}"):
        return stripped[3:-2].strip()
    return stripped


def status_functions(expr: str) -> frozenset[str]:
    """Return the GitHub status-check function names called by ``expr``."""
    tokens = _tokenize(unwrap_expression(expr))
    found: set[str] = set()
    for index, (kind, text) in enumerate(tokens[:-1]):
        if kind == "name" and tokens[index + 1] == ("punc", "("):
            lower = text.lower()
            if lower in _STATUS_FUNCTIONS:
                found.add(lower)
    return frozenset(found)


def evaluate(expr: str, context: Mapping[str, Any]) -> bool:
    """
    Evaluate a GitHub Actions ``if:`` expression to a bool for
    ``context``."""
    return bool(evaluate_value(expr, context))


def evaluate_value(expr: str, context: Mapping[str, Any]) -> object:
    """
    Evaluate an expression to its VALUE, for the keys that produce strings
    rather than decisions (``environment:``, ``concurrency.group``, …).

    Accepts the ``${{ … }}`` wrapper those keys are written with; ``if:``
    omits it, so ``evaluate`` sees the bare expression either way.
    """
    return _Parser(_tokenize(unwrap_expression(expr))).run(context)


def pull_request_event(
    action: str,
    *,
    label: str | None = None,
    labels: list[str] | None = None,
    db_mode: str | None = None,
) -> Context:
    """Build a `github` + `steps` context for a pull_request event scenario."""
    return {
        "github": {
            "event_name": "pull_request",
            "event": {
                "action": action,
                "label": {"name": label} if label is not None else None,
                "pull_request": {
                    "number": "3177",
                    "labels": [{"name": n} for n in (labels or [])],
                },
            },
        },
        "steps": {"pr": {"outputs": {"db_mode": db_mode}}},
    }


def workflow_dispatch_event(*, db_mode: str | None = None, inputs: dict[str, str] | None = None) -> Context:
    return {
        "github": {"event_name": "workflow_dispatch", "event": {}},
        "inputs": inputs or {},
        "steps": {"pr": {"outputs": {"db_mode": db_mode}}},
    }


def schedule_event() -> Context:
    """A cron trigger: `inputs` is empty, so every `inputs.*` read is null."""
    return {
        "github": {"event_name": "schedule", "event": {}},
        "inputs": {},
        "steps": {"pr": {"outputs": {"db_mode": None}}},
    }
