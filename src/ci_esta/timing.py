"""Timing arithmetic shared by measurements, reporting and drill accounting."""
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Literal, overload


@overload
def elapsed_seconds(start: datetime | None, end: datetime | None, *, strict: Literal[True]) -> float: ...


@overload
def elapsed_seconds(start: datetime | None, end: datetime | None, *, strict: Literal[False] = False) -> float | None: ...


def elapsed_seconds(start: datetime | None, end: datetime | None, *, strict: bool = False) -> float | None:
    if start is None or end is None or end < start:
        if strict:
            raise ValueError("measurement timestamps unavailable or invalid")
        return None
    return (end - start).total_seconds()


def parse_iso_utc(value: object, *, assume_utc: bool = False) -> datetime | None:
    """Normalize an ISO time. Only sources defining implicit UTC may omit an offset."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        instant = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if instant.tzinfo is None:
            return instant.replace(tzinfo=timezone.utc) if assume_utc else None
        return instant.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def iso_elapsed_seconds(start: object, end: object) -> float | None:
    if not isinstance(start, str) or not isinstance(end, str):
        return None
    return elapsed_seconds(datetime.fromisoformat(start), datetime.fromisoformat(end))


def span_seconds(starts: Iterable[float], ends: Iterable[float]) -> float | None:
    first, last = min(starts, default=None), max(ends, default=None)
    return None if first is None or last is None or last < first else last - first


def format_duration(seconds: float | None, *, rounded: bool = False, hours: bool = True,
                    style: Literal["elapsed", "runner", "precise"] = "elapsed") -> str:
    if seconds is None:
        return "unavailable"
    if style == "runner":
        return f"{seconds / 60:.0f} runner-min" if seconds >= 60 else f"{seconds:.0f} runner-s"
    if style == "precise" and round(seconds, 2) < 60:
        return f"{seconds:.2f}s"
    minutes, secs = divmod(round(seconds) if rounded or style == "precise" else int(seconds), 60)
    if hours and minutes >= 60:
        whole_hours, minutes = divmod(minutes, 60)
        return f"{whole_hours}h {minutes}m {secs}s"
    return f"{minutes}m {secs}s" if minutes else f"{secs}s"
