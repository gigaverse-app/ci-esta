"""Generic GitHub Actions workflow helpers for testing job admission and validation gates."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any, Literal, TypeVar

from ci_esta.testing.gha_expressions import Context, evaluate, evaluate_value, status_functions

StepT = TypeVar("StepT", bound=Mapping[str, Any])
_VALIDATION_GATE_USES = re.compile(r"(?:^|/)validation-gate(?:@|$)")


def find_step(steps: Sequence[StepT], value: str, *, key: Literal["id", "name"] = "id") -> StepT:
    """Return the first step matching ``step.get(key) == value`` or raise ``KeyError``."""
    for step in steps:
        if step.get(key) == value:
            return step
    raise KeyError(f"missing workflow step with {key}={value!r}")


def _normalize_needs(raw: object) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, str):
        return (raw,)
    if isinstance(raw, Sequence):
        return tuple(str(item) for item in raw)
    raise TypeError(f"unsupported needs declaration: {raw!r}")


def _need_result(context: Mapping[str, Any], job_id: str) -> str | None:
    needs = context.get("needs")
    if not isinstance(needs, Mapping):
        return None
    entry = needs.get(job_id)
    if not isinstance(entry, Mapping):
        return None
    result = entry.get("result")
    return result if isinstance(result, str) else None


def _job_status_flags(
    job: Mapping[str, Any],
    context: Mapping[str, Any],
    *,
    cancelled: bool,
) -> tuple[bool, bool, bool]:
    is_cancelled = bool(cancelled or context.get("cancelled", False))
    needs = _normalize_needs(job.get("needs"))
    if needs:
        # INVARIANT: In GitHub Actions, job-level `success()` is true only when the run
        # is not cancelled AND every direct `needs` ancestor concluded `success`. A
        # `skipped`, `failure`, `cancelled`, or missing ancestor makes `success()` false.
        dep_results = [_need_result(context, dep) for dep in needs]
        job_success = (not is_cancelled) and all(result == "success" for result in dep_results)
        job_failure = any(result == "failure" for result in dep_results)
    else:
        job_success = (not is_cancelled) and bool(context.get("success", True))
        job_failure = bool(context.get("failure", False))
    return is_cancelled, job_success, job_failure


def job_admitted(job: Mapping[str, Any], context: Mapping[str, Any], *, cancelled: bool = False) -> bool:
    """
    Evaluate whether GitHub Actions admits ``job`` (or a single step) under ``context``.

    Models GitHub Actions job admission rules:
    - Omitting ``if:`` defaults to ``success()``.
    - Any ``if:`` without an explicit status-check function (``always()``, ``success()``,
      ``failure()``, or ``cancelled()``) is implicitly gated on ``success()``, which is
      ``False`` when any direct ``needs`` ancestor was ``skipped``, ``failure``,
      ``cancelled``, or has no recorded result.
    - When ``cancelled=True``, only conditions calling ``always()`` or ``cancelled()`` can run.
    """
    is_cancelled, job_success, job_failure = _job_status_flags(job, context, cancelled=cancelled)
    condition = job.get("if")
    if condition is None:
        return job_success
    if isinstance(condition, bool):
        return job_success if condition else False
    if not isinstance(condition, str):
        raise TypeError(f"unsupported if condition type: {type(condition).__name__}")

    funcs = status_functions(condition)
    if is_cancelled and not (funcs & {"always", "cancelled"}):
        return False
    # INVARIANT: Without an explicit status-check function, GitHub prepends `success()`,
    # so a skipped or failed ancestor blocks execution before the `if:` body runs.
    if not funcs and not job_success:
        return False

    eval_context: Context = {
        **context,
        "cancelled": is_cancelled,
        "success": job_success,
        "failure": job_failure,
    }
    return evaluate(condition, eval_context)


def _skip_ws(text: str, pos: int) -> int:
    while pos < len(text) and text[pos].isspace():
        pos += 1
    return pos


def _scan_gha_expression(text: str, start: int) -> tuple[str, int]:
    """Scan a ``${{ ... }}`` block starting at ``start``, ignoring ``}}`` inside single quotes."""
    assert text.startswith("${{", start)
    pos = start + 3
    in_string = False
    while pos < len(text):
        char = text[pos]
        if char == "'":
            if in_string and pos + 1 < len(text) and text[pos + 1] == "'":
                pos += 2
                continue
            in_string = not in_string
            pos += 1
            continue
        if not in_string and text.startswith("}}", pos):
            return text[start : pos + 2], pos + 2
        pos += 1
    raise ValueError(f"unterminated GitHub Actions expression at offset {start}")


def _parse_required_template(template: str) -> dict[str, str]:
    """Parse a validation-gate ``required`` JSON-object template into ``{job_id: raw_value}``."""
    decoder = json.JSONDecoder()
    pos = _skip_ws(template, 0)
    if pos >= len(template) or template[pos] != "{":
        raise ValueError("validation-gate required input must be a JSON object or expression")
    pos = _skip_ws(template, pos + 1)
    entries: dict[str, str] = {}
    if pos < len(template) and template[pos] == "}":
        pos = _skip_ws(template, pos + 1)
        if pos != len(template):
            raise ValueError(f"unexpected trailing content in required map at offset {pos}")
        return entries

    while pos < len(template):
        key, pos = decoder.raw_decode(template, pos)
        if not isinstance(key, str):
            raise ValueError(f"validation-gate required key must be a string, got {key!r}")
        if key in entries:
            raise ValueError(f"duplicate validation-gate required key: {key!r}")
        pos = _skip_ws(template, pos)
        if pos >= len(template) or template[pos] != ":":
            raise ValueError(f"expected ':' after key {key!r} at offset {pos}")
        pos = _skip_ws(template, pos + 1)
        if template.startswith("${{", pos):
            raw_value, pos = _scan_gha_expression(template, pos)
        elif template.startswith("true", pos) and (pos + 4 == len(template) or template[pos + 4] in " \t\r\n,}"):
            raw_value, pos = "true", pos + 4
        elif template.startswith("false", pos) and (pos + 5 == len(template) or template[pos + 5] in " \t\r\n,}"):
            raw_value, pos = "false", pos + 5
        else:
            raise ValueError(f"unsupported value for required key {key!r} at offset {pos}")
        entries[key] = raw_value
        pos = _skip_ws(template, pos)
        if pos < len(template) and template[pos] == ",":
            pos = _skip_ws(template, pos + 1)
            continue
        if pos < len(template) and template[pos] == "}":
            pos = _skip_ws(template, pos + 1)
            if pos != len(template):
                raise ValueError(f"unexpected trailing content in required map at offset {pos}")
            return entries
        raise ValueError(f"expected ',' or '}}' after required key {key!r} at offset {pos}")

    raise ValueError("unterminated validation-gate required map")


def _format_gha_value(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    return str(value)


def _is_single_expression(text: str) -> bool:
    if not text.startswith("${{"):
        return False
    _, end = _scan_gha_expression(text, 0)
    return end == len(text)


def _render_string_input(raw: object, context: Mapping[str, Any]) -> str:
    if not isinstance(raw, str):
        return _format_gha_value(raw)
    stripped = raw.strip()
    if _is_single_expression(stripped):
        return _format_gha_value(evaluate_value(stripped, context))

    parts: list[str] = []
    pos = 0
    while pos < len(raw):
        idx = raw.find("${{", pos)
        if idx < 0:
            parts.append(raw[pos:])
            break
        parts.append(raw[pos:idx])
        expr, next_pos = _scan_gha_expression(raw, idx)
        parts.append(_format_gha_value(evaluate_value(expr, context)))
        pos = next_pos
    return "".join(parts)


def _find_validation_gate_step(gate_job: Mapping[str, Any], gate_name: str) -> Mapping[str, Any]:
    steps = gate_job.get("steps")
    if not isinstance(steps, Sequence):
        raise LookupError(f"gate job {gate_name!r} has no steps")
    for step in steps:
        if isinstance(step, Mapping) and _VALIDATION_GATE_USES.search(str(step.get("uses", ""))):
            return step
    raise LookupError(f"gate job {gate_name!r} has no validation-gate step")


def _bool_decision(value: object, job_id: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"validation-gate decision for {job_id!r} must be a boolean, got {value!r}")
    return value


def gate_requires(
    jobs: Mapping[str, Mapping[str, Any]],
    job_id: str,
    context: Mapping[str, Any],
    *,
    gate: str = "gate",
    cancelled: bool = False,
) -> bool:
    """
    Evaluate whether ``jobs[gate]``'s ``validation-gate`` step requires ``job_id`` to succeed.

    Supports all three ``actions/validation-gate`` contracts:
    - Explicit ``with.required`` JSON map (evaluating only ``job_id``'s expression)
    - Lane-driven ``with.lane-jobs`` + ``with.lanes`` + ``with.planner``
    - Plain gate (omitted ``required`` and ``lane-jobs``), requiring every direct need
    """
    if gate not in jobs:
        raise KeyError(f"missing gate job {gate!r}")
    gate_job = jobs[gate]
    step = _find_validation_gate_step(gate_job, gate)
    is_cancelled, job_success, job_failure = _job_status_flags(gate_job, context, cancelled=cancelled)
    eval_context: Context = {
        **context,
        "cancelled": is_cancelled,
        "success": job_success,
        "failure": job_failure,
    }
    inputs = step.get("with")
    with_map: Mapping[str, Any] = inputs if isinstance(inputs, Mapping) else {}

    classifier = with_map.get("release-job")
    if classifier and _need_result(context, job_id) == "skipped":
        direct = _normalize_needs(gate_job.get("needs"))
        waived = json.loads(_render_string_input(with_map.get("release-waive", "[]"), eval_context))
        if (
            not isinstance(waived, list)
            or not waived
            or any(key not in direct for key in waived)
            or len(set(waived)) != len(waived)
            or classifier not in direct
            or classifier in waived
        ):
            raise ValueError("invalid validation-gate release waiver")
        if (
            job_id in waived
            and _need_result(context, classifier) == "success"
            and _render_string_input(with_map.get("release-only"), eval_context) == "true"
        ):
            return False

    required_raw = with_map.get("required")
    if isinstance(required_raw, str) and required_raw.strip():
        stripped = required_raw.strip()
        if _is_single_expression(stripped):
            resolved = evaluate_value(stripped, eval_context)
            parsed = json.loads(resolved) if isinstance(resolved, str) else resolved
            if not isinstance(parsed, Mapping):
                raise ValueError("validation-gate required expression must resolve to a JSON object")
            if job_id not in parsed:
                raise KeyError(f"missing required entry for {job_id!r}")
            return _bool_decision(parsed[job_id], job_id)

        entries = _parse_required_template(stripped)
        if job_id not in entries:
            raise KeyError(f"missing required entry for {job_id!r}")
        raw_entry = entries[job_id]
        if raw_entry in {"true", "false"}:
            return raw_entry == "true"
        return _bool_decision(evaluate_value(raw_entry, eval_context), job_id)

    direct_needs = _normalize_needs(gate_job.get("needs"))
    if job_id not in direct_needs:
        raise KeyError(f"job {job_id!r} is not a direct prerequisite of gate job {gate!r}")

    lane_jobs_raw = _render_string_input(with_map.get("lane-jobs", "{}"), eval_context).strip() or "{}"
    lane_jobs = json.loads(lane_jobs_raw)
    if not isinstance(lane_jobs, dict):
        raise ValueError("validation-gate lane-jobs must resolve to a JSON object")
    if not lane_jobs or job_id not in lane_jobs:
        return True

    planner = _render_string_input(with_map.get("planner", "select-tests"), eval_context).strip() or "select-tests"
    if planner not in direct_needs:
        raise ValueError(f"validation-gate planner {planner!r} must be a direct prerequisite of {gate!r}")
    if job_id == planner:
        raise ValueError(f"invalid lane-jobs mapping for {job_id!r}: planner cannot waive itself")
    lanes_raw = _render_string_input(with_map.get("lanes", "{}"), eval_context).strip() or "{}"
    lanes = json.loads(lanes_raw)
    if not isinstance(lanes, dict):
        raise ValueError("validation-gate lanes must resolve to a JSON object")
    mapped_lanes = lane_jobs[job_id]
    if (
        not isinstance(mapped_lanes, list)
        or not mapped_lanes
        or any(not isinstance(x, str) or not x for x in mapped_lanes)
    ):
        raise ValueError(f"invalid lane-jobs mapping for {job_id!r}")
    # INVARIANT: Matches actions/validation-gate/gate.cjs selectedRequirements — a mapped
    # job may be skipped only when the planner succeeded and every affecting lane is literal false.
    waived = _need_result(context, planner) == "success" and all(lanes.get(lane) is False for lane in mapped_lanes)
    return not waived
