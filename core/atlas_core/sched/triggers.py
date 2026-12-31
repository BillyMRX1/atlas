"""Trigger validation and due-time computation. Pure functions, no I/O."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from collections.abc import Iterator
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter

DEFAULT_TZ = "UTC"          # used only when a schedule names no zone; never depends on the machine
MIN_INTERVAL = 60

_ONCE_KEYS = {"at", "timezone"}
_INTERVAL_KEYS = {"every_seconds", "anchor", "timezone"}
_CRON_KEYS = {"expression", "timezone"}
_TYPE_KEYS = {"once": _ONCE_KEYS, "interval": _INTERVAL_KEYS, "cron": _CRON_KEYS, "manual": set()}


class TriggerError(ValueError):
    """Raised when a trigger dict is invalid."""

    code = "invalid_trigger"


@dataclass(frozen=True)
class Due:
    key: str
    at: datetime  # UTC


def _fail(msg: str) -> None:
    raise TriggerError(msg)


def time_zone(name: Any) -> ZoneInfo:
    if not isinstance(name, str) or not name:
        _fail("timezone must be a non-empty string")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        _fail(f"unknown timezone {name!r}")
        raise AssertionError  # unreachable


def _local_str(value: Any, what: str) -> None:
    if not isinstance(value, str) or not value:
        _fail(f"{what} must be a local time string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        _fail(f"{what} is not a valid time {value!r}")
        return
    if parsed.tzinfo is not None:
        _fail(f"{what} must not include a UTC offset")


def _validate(trigger: dict) -> tuple[str, ZoneInfo]:
    if not isinstance(trigger, dict):
        _fail("trigger must be a dict")
    ttype = trigger.get("type")
    if ttype not in _TYPE_KEYS:
        _fail(f"unknown trigger type {ttype!r}")
        raise AssertionError
    allowed = {"type"} | _TYPE_KEYS[ttype]
    extra = set(trigger) - allowed
    if extra:
        _fail(f"unknown key(s) {sorted(extra)} for trigger type {ttype!r}")
    missing = allowed - {"timezone"} - set(trigger)
    if missing:
        _fail(f"missing key(s) {sorted(missing)} for trigger type {ttype!r}")
    return ttype, time_zone(trigger.get("timezone", DEFAULT_TZ))


def validate(trigger: dict) -> None:
    ttype, zone = _validate(trigger)
    if ttype == "manual":
        return
    if ttype == "once":
        _local_str(trigger["at"], "'at'")
    elif ttype == "interval":
        every = trigger["every_seconds"]
        if not isinstance(every, int) or isinstance(every, bool) or every < MIN_INTERVAL:
            _fail(f"'every_seconds' must be an integer >= {MIN_INTERVAL}")
        _local_str(trigger["anchor"], "'anchor'")
    else:
        expr = trigger["expression"]
        if not isinstance(expr, str) or not expr.strip():
            _fail("'expression' must be a non-empty cron string")
        if expr.strip().startswith("@"):
            _fail("cron @aliases are not supported; use 5 fields")
        if len(expr.split()) != 5:
            _fail("cron expression must have exactly 5 fields")
        if not croniter.is_valid(expr):
            _fail(f"invalid cron expression {expr!r}")
        if not croniter.is_valid(expr, strict=True):
            _fail(f"cron expression {expr!r} can never occur")


def _fixed_times(expr: str) -> bool:
    """Minute and hour are plain numbers or lists: the owner means a time of day, not a frequency."""
    minute, hour = expr.split()[:2]
    return all(part.isdigit() for f in (minute, hour) for part in f.split(","))


def _instants(wall: datetime, zone: ZoneInfo, fixed: bool) -> list[Due]:
    """The real moments a wall-clock time stands for: usually one, none or one in a spring gap, two in autumn."""
    key = f"local:{wall:%Y-%m-%dT%H:%M}"
    first, second = (wall.replace(tzinfo=zone, fold=f).astimezone(timezone.utc) for f in (0, 1))
    if first.astimezone(zone).replace(tzinfo=None) != wall and second.astimezone(zone).replace(tzinfo=None) != wall:
        if not fixed:
            return []                             # a frequency simply continues after the gap
        probe = wall                              # a time of day runs once, at the first minute that exists
        while probe.replace(tzinfo=zone).astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) != probe:
            probe += timedelta(minutes=1)
        return [Due(key, probe.replace(tzinfo=zone).astimezone(timezone.utc))]
    if first == second or fixed:
        return [Due(key, first)]
    return [Due(key, first), Due(key + "#2", second)]


_SETTLE = timedelta(hours=4)      # longer than any clock change, so nothing earlier can still appear


def _stream(trigger: dict, after: datetime) -> Iterator[Due]:
    """Every due time strictly after `after`, in real-time order."""
    kind, zone = trigger["type"], time_zone(trigger.get("timezone", DEFAULT_TZ))
    if kind == "manual":
        return
    if kind == "once":
        due = _instants(datetime.fromisoformat(trigger["at"]), zone, True)[0]
        if due.at > after:
            yield due
        return
    if kind == "interval":
        every = trigger["every_seconds"]
        anchor = _instants(datetime.fromisoformat(trigger["anchor"]), zone, True)[0].at
        n = max((after - anchor) // timedelta(seconds=every) + 1, 0)
        while True:
            at = anchor + timedelta(seconds=every * n)
            yield Due(f"utc:{int(at.timestamp())}", at)
            n += 1
    expr = trigger["expression"]
    fixed, waiting, last = _fixed_times(expr), [], after
    walls = croniter(expr, after.astimezone(zone).replace(tzinfo=None) - _SETTLE)      # local wall-clock steps
    while True:
        try:
            wall = walls.get_next(datetime)
        except ValueError:                        # croniter found no further date
            wall = None
        now = None if wall is None else wall.replace(tzinfo=zone).astimezone(timezone.utc)
        ready = [d for d in waiting if now is None or now - d.at > _SETTLE]
        waiting = [d for d in waiting if now is not None and now - d.at <= _SETTLE]
        for due in sorted(ready, key=lambda d: d.at):
            if due.at > last:                     # two wall times can meet at the end of a gap: run once
                last = due.at
                yield due
        if wall is None:
            return
        waiting += _instants(wall, zone, fixed)


def _check(value: datetime, what: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        _fail(f"{what} must be an aware datetime")
    return value.astimezone(timezone.utc)


def next_due(trigger: dict, after: datetime) -> Due | None:
    """The first due time strictly later than `after`, or None when there is none left."""
    validate(trigger)
    return next(_stream(trigger, _check(after, "'after'")), None)


def due_between(trigger: dict, after: datetime, until: datetime, limit: int = 1000) -> list[Due]:
    """Due times with after < at <= until, oldest first, at most `limit`."""
    validate(trigger)
    end, out = _check(until, "'until'"), []
    for due in _stream(trigger, _check(after, "'after'")):
        if due.at > end or len(out) >= limit:
            break
        out.append(due)
    return out


_DAYS = {"0": "Sunday", "1": "Monday", "2": "Tuesday", "3": "Wednesday", "4": "Thursday", "5": "Friday", "6": "Saturday", "7": "Sunday"}


def describe(trigger: dict) -> str:
    """Short plain English for people; anything unusual shows the expression itself."""
    validate(trigger)
    tz = trigger.get("timezone", DEFAULT_TZ)
    if trigger["type"] == "manual":
        return "when asked"
    if trigger["type"] == "once":
        return f"once on {trigger['at'][:10]} at {trigger['at'][11:16]} ({tz})"
    if trigger["type"] == "interval":
        n = trigger["every_seconds"]
        for size, unit in ((86400, "day"), (3600, "hour"), (60, "minute"), (1, "second")):
            if n % size == 0:
                return f"every {unit}" if n == size else f"every {n // size} {unit}s"
    minute, hour, day, month, weekday = trigger["expression"].split()
    if minute.isdigit() and hour.isdigit() and (day, month) == ("*", "*"):
        when = "every day" if weekday == "*" else "weekdays" if weekday == "1-5" else f"every {_DAYS[weekday]}" if weekday in _DAYS else None
        if when:
            return f"{when} at {int(hour):02d}:{int(minute):02d} ({tz})"
    return f"cron '{trigger['expression']}' ({tz})"
