"""Schedule timing: next fire times, validation, blackout windows. All instants are NAIVE UTC datetimes at the
boundary (that is how the database stores them); wall-clock math happens in the schedule's IANA time zone.

DST rules (explicit, tested):
  * Non-existent local time (spring forward): the run fires at the first valid instant after the gap, once.
  * Repeated local time (fall back): fixed-hour cron / calendar entries fire ONCE (first occurrence); wildcard-hour
    expressions (`*`, `*/n`) fire in both occurrences because they are elapsed-time patterns.
  * `interval` schedules are absolute elapsed time and are unaffected by DST."""
from __future__ import annotations

import calendar as _cal
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter

KINDS = ("interval", "cron", "calendar")
UNIT_SECONDS = {"seconds": 1, "minutes": 60, "hours": 3600, "days": 86400}
MIN_INTERVAL_SECONDS = 60
DAYS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]
UTC = timezone.utc


def tz_of(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, KeyError) as e:
        raise ValueError(f"unknown time zone '{name}' (use an IANA name such as 'Europe/London')") from e


def _utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC)


def _naive_utc(dt: datetime) -> datetime:
    return dt.astimezone(UTC).replace(tzinfo=None)


def _hm(s: str, what: str) -> time:
    try:
        h, m = s.split(":")
        return time(int(h), int(m))
    except Exception as e:  # noqa: BLE001
        raise ValueError(f"{what} must be HH:MM, got '{s}'") from e


def _local(date_: date, t: time, tz: ZoneInfo) -> datetime:
    """Local wall time -> aware datetime; a non-existent time moves to the first valid instant after the gap."""
    d = datetime.combine(date_, t, tzinfo=tz)  # fold=0: first occurrence when ambiguous
    back = d.astimezone(UTC).astimezone(tz)
    if back.replace(tzinfo=None) != d.replace(tzinfo=None):  # fell into a spring-forward gap
        return back
    return d


# ---------------------------------------------------------------- validation
def validate_spec(kind: str, spec: dict, tz_name: str, anchor: datetime | None = None) -> None:
    tz_of(tz_name)
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}")
    if kind == "interval":
        unit = spec.get("unit", "minutes")
        if unit not in UNIT_SECONDS:
            raise ValueError(f"interval unit must be one of {list(UNIT_SECONDS)}")
        try:
            n = int(spec.get("every", 0))
        except (TypeError, ValueError) as e:
            raise ValueError("interval 'every' must be a whole number") from e
        if n * UNIT_SECONDS[unit] < MIN_INTERVAL_SECONDS:
            raise ValueError(f"interval must be at least {MIN_INTERVAL_SECONDS} seconds")
    elif kind == "cron":
        expr = str(spec.get("expr", "")).strip()
        if len(expr.split()) != 5:
            raise ValueError("cron needs exactly 5 fields: minute hour day-of-month month day-of-week")
        if not croniter.is_valid(expr):
            raise ValueError(f"invalid cron expression '{expr}'")
    else:
        if "monthly" in spec:
            m = spec["monthly"]
            if m.get("day") not in ("last", "last_business") and not (isinstance(m.get("day"), int) and 1 <= m["day"] <= 31):
                raise ValueError("monthly.day must be 1-31, 'last' or 'last_business'")
            _hm(str(m.get("time", "")), "monthly.time")
        elif "dates" in spec:
            if not spec["dates"]:
                raise ValueError("dates must not be empty")
            for d in spec["dates"]:
                try:
                    datetime.fromisoformat(d)
                except Exception as e:  # noqa: BLE001
                    raise ValueError(f"date '{d}' must be an ISO local date-time like 2026-12-31T23:00") from e
        else:
            raise ValueError("calendar spec needs 'monthly' or 'dates'")


def validate_blackouts(blackouts: list[dict]) -> None:
    for b in blackouts:
        for d in b.get("days", []):
            if d not in DAYS:
                raise ValueError(f"blackout day '{d}' must be one of {DAYS}")
        if bool(b.get("start")) != bool(b.get("end")):
            raise ValueError("a blackout time window needs both start and end")
        if b.get("start"):
            _hm(b["start"], "blackout start"); _hm(b["end"], "blackout end")
        for k in ("from", "to"):
            if b.get(k):
                try:
                    date.fromisoformat(b[k])
                except ValueError as e:
                    raise ValueError(f"blackout {k} must be YYYY-MM-DD") from e
        if not (b.get("days") or b.get("start") or b.get("from") or b.get("to")):
            raise ValueError("an empty blackout window would block everything; give days, a time window or dates")


# ---------------------------------------------------------------- next fire time
def next_fire(kind: str, spec: dict, tz_name: str, after: datetime, anchor: datetime | None = None) -> datetime | None:
    """First fire instant strictly after `after` (naive UTC), or None if the schedule has no further runs."""
    tz = tz_of(tz_name)
    if kind == "interval":
        step = int(spec["every"]) * UNIT_SECONDS[spec.get("unit", "minutes")]
        base = anchor or datetime(2020, 1, 1)
        if after < base:
            return base
        k = int((after - base).total_seconds() // step) + 1  # drift-free: multiples of step from the anchor
        return base + timedelta(seconds=k * step)
    if kind == "cron":
        return _next_cron(spec["expr"].strip(), tz, after)
    return _next_calendar(spec, tz, after)


def _next_cron(expr: str, tz: ZoneInfo, after: datetime) -> datetime | None:
    hour_field = expr.split()[1]
    fixed_hour = not (hour_field == "*" or hour_field.startswith("*/"))
    it = croniter(expr, _utc(after).astimezone(tz))
    for _ in range(10_000):
        cand = it.get_next(datetime)
        if fixed_hour and cand.astimezone(tz).fold == 1:  # second pass through a repeated hour: skip
            continue
        cand_utc = _naive_utc(cand)
        if cand_utc > after:
            return cand_utc
    return None


def _next_calendar(spec: dict, tz: ZoneInfo, after: datetime) -> datetime | None:
    if "dates" in spec:
        cands = sorted(_naive_utc(_local(datetime.fromisoformat(d).date(), datetime.fromisoformat(d).time(), tz))
                       for d in spec["dates"])
        return next((c for c in cands if c > after), None)
    m = spec["monthly"]
    t = _hm(m["time"], "monthly.time")
    local_now = _utc(after).astimezone(tz)
    y, mo = local_now.year, local_now.month
    for _ in range(30):
        last = _cal.monthrange(y, mo)[1]
        day = m["day"]
        if day == "last":
            d = last
        elif day == "last_business":
            d = last
            while date(y, mo, d).weekday() >= 5:
                d -= 1
        else:
            d = min(day, last)  # day 31 in a 30-day month fires on the last day
        cand = _naive_utc(_local(date(y, mo, d), t, tz))
        if cand > after:
            return cand
        mo += 1
        if mo == 13:
            y, mo = y + 1, 1
    return None


def next_n(kind: str, spec: dict, tz_name: str, after: datetime, n: int, anchor: datetime | None = None) -> list[datetime]:
    out, cur = [], after
    for _ in range(n):
        cur = next_fire(kind, spec, tz_name, cur, anchor)
        if cur is None:
            break
        out.append(cur)
    return out


# ---------------------------------------------------------------- blackout windows
def in_blackout(blackouts: list[dict], when: datetime, tz_name: str) -> bool:
    """True if `when` (naive UTC) falls in any blackout window, evaluated in the schedule's time zone."""
    local = _utc(when).astimezone(tz_of(tz_name))
    return any(_window_hit(b, local) for b in blackouts)


def _window_hit(b: dict, local: datetime) -> bool:
    def on_day(day: date, tm: time | None, start: time | None, end: time | None, is_spill: bool) -> bool:
        if b.get("from") and day < date.fromisoformat(b["from"]):
            return False
        if b.get("to") and day > date.fromisoformat(b["to"]):
            return False
        if b.get("days") and DAYS[day.weekday()] not in b["days"]:
            return False
        if start is None:
            return not is_spill  # whole-day window
        if start <= end:  # same-day window
            return (not is_spill) and start <= tm < end
        # window crosses midnight: [start, 24:00) on `day`, then [00:00, end) the next morning
        return (tm >= start) if not is_spill else (tm < end)

    start = _hm(b["start"], "start") if b.get("start") else None
    end = _hm(b["end"], "end") if b.get("end") else None
    today, tm = local.date(), local.time()
    if on_day(today, tm, start, end, False):
        return True
    return start is not None and start > end and on_day(today - timedelta(days=1), tm, start, end, True)
