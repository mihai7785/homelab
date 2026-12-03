"""`scheduled_at`: strict ISO 8601 local time, always interpreted in Europe/Bucharest.

The draft must carry an explicit numeric offset (`+02:00` winter, `+03:00`
summer) and that offset must be the one Europe/Bucharest really has at the
declared instant. The offset is what distinguishes the two 03:xx hours of the
autumn fold; the 03:xx hour skipped in spring does not exist and is refused.

The zone rule is embedded (EU rule, in force for Romania since 1997) so the
result is deterministic whatever tzdata the host has. When the host does have
IANA tzdata, it must agree; a disagreement (e.g. a future tzdata change) is
refused rather than guessed.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

ZONE_NAME = "Europe/Bucharest"
STANDARD_MINUTES = 120
SUMMER_MINUTES = 180
MIN_YEAR, MAX_YEAR = 2000, 2099
MAX_LENGTH = 40

_STRICT_RE = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2})(?::([0-9]{2}))?"
                        r"([+-])([0-9]{2}):([0-9]{2})")
_NAIVE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2})?")
_ZULU_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2})?[Zz]")
_WEEKDAYS = ("luni", "marți", "miercuri", "joi", "vineri", "sâmbătă", "duminică")
_MONTHS = ("ian", "feb", "mar", "apr", "mai", "iun", "iul", "aug", "sep", "oct", "nov", "dec")


class ScheduleError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Schedule:
    original: str          # the exact string from meta.json (bound into the hash)
    utc: float             # POSIX seconds; the timer and every comparison use this
    offset_minutes: int
    local: datetime        # naive wall-clock time as written


def _last_sunday_0100_utc(year: int, month: int) -> datetime:
    day = max(d for d in range(25, 32) if datetime(year, month, d).weekday() == 6)
    return datetime(year, month, day, 1, 0, tzinfo=timezone.utc)


def rule_offset_minutes(utc_ts: float) -> int:
    """Europe/Bucharest UTC offset: EET, EEST from last Sunday of March to last
    Sunday of October, both switches at 01:00 UTC."""
    t = datetime.fromtimestamp(utc_ts, timezone.utc)
    start, end = _last_sunday_0100_utc(t.year, 3), _last_sunday_0100_utc(t.year, 10)
    return SUMMER_MINUTES if start <= t < end else STANDARD_MINUTES


_IANA = None
_IANA_LOADED = False


def _iana_zone():
    global _IANA, _IANA_LOADED
    if not _IANA_LOADED:
        try:
            from zoneinfo import ZoneInfo
            _IANA = ZoneInfo(ZONE_NAME)
        except Exception:  # noqa: BLE001 - no tzdata on this host: the embedded rule stands
            _IANA = None
        _IANA_LOADED = True
    return _IANA


def iana_available() -> bool:
    return _iana_zone() is not None


def bucharest_offset_minutes(utc_ts: float) -> int:
    offset = rule_offset_minutes(utc_ts)
    zone = _iana_zone()
    if zone is not None:
        iana = int(datetime.fromtimestamp(utc_ts, zone).utcoffset().total_seconds() // 60)
        if iana != offset:
            raise ScheduleError("scheduled_at_tzdata_disagreement")
    return offset


def _in_spring_gap(local: datetime) -> bool:
    start = _last_sunday_0100_utc(local.year, 3)
    gap_start = (start + timedelta(minutes=STANDARD_MINUTES)).replace(tzinfo=None)
    return gap_start <= local < gap_start + timedelta(hours=1)


def parse_scheduled_at(value) -> Schedule:
    if value is None:
        raise ScheduleError("scheduled_at_null")
    if not isinstance(value, str):
        raise ScheduleError("scheduled_at_not_string")
    if len(value) <= MAX_LENGTH and _ZULU_RE.fullmatch(value):
        raise ScheduleError("scheduled_at_utc_designator")
    if len(value) <= MAX_LENGTH and _NAIVE_RE.fullmatch(value):
        raise ScheduleError("scheduled_at_missing_offset")
    match = _STRICT_RE.fullmatch(value) if len(value) <= MAX_LENGTH else None
    if not match:
        raise ScheduleError("scheduled_at_malformed")
    year, month, day, hour, minute, second, sign, off_h, off_m = match.groups()
    try:
        local = datetime(int(year), int(month), int(day), int(hour), int(minute), int(second or 0))
    except ValueError:
        raise ScheduleError("scheduled_at_invalid_date") from None
    if not MIN_YEAR <= local.year <= MAX_YEAR:
        raise ScheduleError("scheduled_at_out_of_range")
    offset = (1 if sign == "+" else -1) * (int(off_h) * 60 + int(off_m))
    if _in_spring_gap(local):
        raise ScheduleError("scheduled_at_nonexistent_local_time")
    if offset not in (STANDARD_MINUTES, SUMMER_MINUTES):
        raise ScheduleError("scheduled_at_offset_mismatch")
    instant = (local - timedelta(minutes=offset)).replace(tzinfo=timezone.utc).timestamp()
    if bucharest_offset_minutes(instant) != offset:
        raise ScheduleError("scheduled_at_offset_mismatch")
    return Schedule(value, instant, offset, local)


def format_local(schedule: Schedule) -> str:
    """`sâmbătă 5 dec 2026, 10:00 (Europe/Bucharest, UTC+02:00)`; weekday computed."""
    local = schedule.local
    clock = f"{local.hour:02d}:{local.minute:02d}" + (f":{local.second:02d}" if local.second else "")
    hours, minutes = divmod(schedule.offset_minutes, 60)
    return (f"{_WEEKDAYS[local.weekday()]} {local.day} {_MONTHS[local.month - 1]} {local.year}, {clock} "
            f"({ZONE_NAME}, UTC+{hours:02d}:{minutes:02d})")


def schedule_from_snapshot(original: Optional[str]) -> Optional[Schedule]:
    return None if original is None else parse_scheduled_at(original)
