"""Timing rules for configured execution loops.

``execution.loop.interval_seconds`` delays the next cycle after one completes.
``execution.loop.daily_at`` optionally restricts cycle starts to local clock
times. ``timezone`` selects the IANA timezone for those clock times; omitting it
uses the execution node's local timezone.
"""

from __future__ import annotations

from datetime import datetime, time as wall_time, timedelta
from zoneinfo import ZoneInfo
import re
import time as clock


DAILY_TIME = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


def parse_daily_at(value):
    """Return sorted ``(hour, minute)`` pairs from a validated schedule value."""
    if value is None:
        return ()
    values = [value] if isinstance(value, str) else list(value)
    return tuple(
        sorted(
            {
                (int(item[:2]), int(item[3:]))
                for item in values
            }
        )
    )


def _next_daily_time(times, after, timezone_name=None):
    """Return the first configured local clock time strictly after ``after``."""
    if timezone_name:
        zone = ZoneInfo(timezone_name)
        base = datetime.fromtimestamp(after, zone)
        candidates = []
        for hour, minute in times:
            day = base.date()
            candidate = datetime.combine(day, wall_time(hour, minute), tzinfo=zone)
            if candidate <= base:
                candidate = datetime.combine(day + timedelta(days=1), wall_time(hour, minute), tzinfo=zone)
            candidates.append(candidate.timestamp())
        return min(candidates)
    base = datetime.fromtimestamp(after)
    candidates = []
    for hour, minute in times:
        day = base.date()
        candidate = datetime.combine(day, wall_time(hour, minute))
        if candidate <= base:
            candidate += timedelta(days=1)
        candidates.append(candidate.timestamp())
    return min(candidates)


def next_loop_run(loop, completed_at):
    """Return the next epoch second after a completed cycle, or ``None`` for immediate."""
    interval = loop.get("interval_seconds") or 0
    ready_at = completed_at + max(0, int(interval))
    times = parse_daily_at(loop.get("daily_at"))
    if times:
        return _next_daily_time(times, ready_at, loop.get("timezone"))
    return ready_at if interval > 0 else None


def initial_loop_run(loop, created_at):
    """Schedule the first cycle for ``daily_at``; interval-only loops start immediately."""
    times = parse_daily_at(loop.get("daily_at"))
    if not times:
        return None
    return _next_daily_time(times, created_at, loop.get("timezone"))


def loop_due(instance, now=None):
    """Whether a persisted loop wait has elapsed."""
    due = instance.get("next_run_at")
    if due is None:
        return True
    if isinstance(due, bool) or not isinstance(due, (int, float)):
        return True
    return (clock.time() if now is None else now) >= due
