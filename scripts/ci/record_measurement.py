"""Record composite-action facts without requiring an installed CI-esta package."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

VALID_CACHE_SOURCES = {"host", "peer", "r2", "lookup", "none"}
VALID_ACTIVITIES = {"pytest", "dependency_setup", "cache_operation", "shard_processes"}
OPERATION_MARKER_PREFIX = "[ci-esta-op] "


def _parse_utc(value: str) -> datetime | None:
    raw = value.strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.astimezone(timezone.utc) if parsed.tzinfo is not None else None


def _format_utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _operation_metadata() -> dict[str, object]:
    extra: dict[str, object] = {}
    runner_name = os.environ.get("RUNNER_NAME", "").strip()
    if runner_name:
        extra["runner_name"] = runner_name[:256]
    activity = os.environ.get("MEASUREMENT_ACTIVITY", "").strip()
    if activity in VALID_ACTIVITIES:
        extra["activity"] = activity
    producer = os.environ.get("MEASUREMENT_PRODUCER", "").strip()
    if producer:
        extra["producer"] = producer[:100]
    started = _parse_utc(os.environ.get("MEASUREMENT_STARTED_AT", ""))
    completed = _parse_utc(os.environ.get("MEASUREMENT_COMPLETED_AT", ""))
    if started is not None:
        if completed is None:
            completed = datetime.now(timezone.utc)
        if completed >= started:
            extra["started_at"] = _format_utc(started)
            extra["completed_at"] = _format_utc(completed)
    return extra


def _emit_operation_marker(kind: str, data: dict[str, object]) -> None:
    started_raw = data.get("started_at")
    completed_raw = data.get("completed_at")
    if not isinstance(started_raw, str) or not isinstance(completed_raw, str):
        return
    activity = data.get("activity") or ("dependency_setup" if kind == "cache" else None)
    if not isinstance(activity, str) or activity not in VALID_ACTIVITIES:
        return
    started = _parse_utc(started_raw)
    completed = _parse_utc(completed_raw)
    if started is None or completed is None or completed < started:
        return
    marker: dict[str, object] = {
        "schema_version": "ci-esta/op/v1",
        "run_id": data["run_id"],
        "run_attempt": data["run_attempt"],
        "head_sha": data["head_sha"],
        "activity": activity,
        "producer": data.get("producer") or f"record-{kind}",
        "job": data["job"],
        "scope": data["scope"],
        "started_at": started_raw,
        "completed_at": completed_raw,
        "duration_seconds": round((completed - started).total_seconds(), 6),
    }
    if "runner_name" in data:
        marker["runner_name"] = data["runner_name"]
    if isinstance(data.get("outcome"), str):
        marker["outcome"] = data["outcome"]
    print(f"{OPERATION_MARKER_PREFIX}{json.dumps(marker, separators=(',', ':'))}", flush=True)


def _cache_metadata() -> dict[str, object]:
    extra: dict[str, object] = {}
    source = os.environ.get("CACHE_SOURCE", "").strip().lower()
    if source in VALID_CACHE_SOURCES:
        extra["cache_source"] = source
    raw_size = os.environ.get("CACHE_SIZE_BYTES", "").strip()
    if raw_size.isascii() and raw_size.isdigit() and len(raw_size) <= 20:
        extra["cache_size_bytes"] = int(raw_size)
    matched_scope = os.environ.get("CACHE_MATCHED_SCOPE", "").strip()
    if matched_scope:
        extra["cache_matched_scope"] = matched_scope[:500]
    return extra


def record(kind: str) -> None:
    event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
    scope = os.environ["MEASUREMENT_SCOPE"]
    attempt = int(os.environ["GITHUB_RUN_ATTEMPT"])
    data = {
        "schema_version": f"ci-esta/{kind}/v1",
        "run_id": int(os.environ["GITHUB_RUN_ID"]), "run_attempt": attempt,
        "head_sha": event.get("pull_request", {}).get("head", {}).get("sha", os.environ["GITHUB_SHA"]),
        "job": os.environ.get("MEASUREMENT_JOB") or os.environ["GITHUB_JOB"], "scope": scope,
        **_operation_metadata(),
    }
    if kind == "cache":
        outcome = "miss"
        if os.environ["CACHE_ENABLED"] != "true":
            outcome = "disabled"
        elif os.environ["CACHE_RESTORE_OUTCOME"] == "failure":
            outcome = "unavailable"
        elif os.environ["CACHE_HIT"] == "true":
            outcome = "hit" if os.environ["CACHE_USABLE"] == "true" else "repaired"
        data.update(outcome=outcome, sync_seconds=float(os.environ["CACHE_SYNC_SECONDS"]), **_cache_metadata())
    elif kind == "cache-operation":
        restore = os.environ.get("CACHE_RESTORE_OUTCOME", "")
        matched = os.environ.get("CACHE_MATCHED_KEY", "")
        primary = os.environ.get("CACHE_PRIMARY_KEY", "")
        hit = os.environ.get("CACHE_HIT", "")
        outcome = "unavailable"
        if restore == "skipped":
            outcome = "skipped"
        elif restore == "success":
            # A false exact-hit flag also occurs when caching is unavailable; require a matched key.
            if matched and primary and hit in {"true", "false"}:
                if (matched == primary) == (hit == "true"):
                    outcome = "exact-hit" if hit == "true" else "fallback-hit"
            elif not matched and not hit:
                outcome = "miss"
        data.update(cache_kind=os.environ["CACHE_KIND"], outcome=outcome,
                    restore_step=os.environ.get("CACHE_RESTORE_STEP", ""),
                    save_step=os.environ.get("CACHE_SAVE_STEP", ""),
                    sync_outcome=os.environ.get("CACHE_SYNC_OUTCOME") or None,
                    **_cache_metadata())
        for phase in ("restore", "save", "sync"):
            value = os.environ.get(f"CACHE_{phase.upper()}_SECONDS")
            data[f"{phase}_seconds"] = float(value) if value else None
    elif kind == "image":
        data.update(digest=os.environ["IMAGE_DIGEST"])
    else:
        raise ValueError(f"unsupported measurement kind: {kind}")
    suffix = hashlib.sha256(f"{data['job']}:{scope}".encode()).hexdigest()[:16]
    name = f"ci-esta-{kind}-{os.environ['GITHUB_JOB']}-{suffix}-{attempt}"
    path = Path(os.environ["RUNNER_TEMP"]) / f"{name}.json"
    path.write_text(json.dumps(data) + "\n")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        output.write(f"measurement-path={path}\nmeasurement-name={name}\n")
    _emit_operation_marker(kind, data)


if __name__ == "__main__":
    try:
        record(sys.argv[1])
    except Exception as error:
        print(f"::warning::Execution measurement unavailable: {error}")
