from datetime import datetime

import pytest

from udi.scheduling.timing import (in_blackout, next_fire, next_n, validate_blackouts, validate_spec)

NY, LON = "America/New_York", "Europe/London"


def U(s):  # naive UTC
    return datetime.fromisoformat(s)


def test_cron_in_time_zone_and_dst_spring_forward_fires_once_after_gap():
    # 02:30 New York does not exist on 2026-03-08: runs at the first valid instant (03:00 EDT = 07:00Z), once
    out = next_n("cron", {"expr": "30 2 * * *"}, NY, U("2026-03-07T12:00"), 3)
    assert out == [U("2026-03-08T07:00"), U("2026-03-09T06:30"), U("2026-03-10T06:30")]


def test_cron_fall_back_fixed_hour_fires_once_but_hourly_fires_in_both_passes():
    daily = next_n("cron", {"expr": "30 1 * * *"}, NY, U("2026-10-31T12:00"), 3)
    assert daily == [U("2026-11-01T05:30"), U("2026-11-02T06:30"), U("2026-11-03T06:30")]  # NOT 05:30 and 06:30 on the 1st
    hourly = next_n("cron", {"expr": "30 * * * *"}, NY, U("2026-11-01T04:45"), 4)
    assert hourly == [U("2026-11-01T05:30"), U("2026-11-01T06:30"), U("2026-11-01T07:30"), U("2026-11-01T08:30")]


def test_cron_weekday_and_strictly_after():
    t = U("2026-12-18T14:00")  # Friday 09:00 NY
    assert next_fire("cron", {"expr": "0 9 * * 1-5"}, NY, t) == U("2026-12-21T14:00")  # Monday
    assert next_fire("cron", {"expr": "0 14 * * *"}, "UTC", t) == U("2026-12-19T14:00")  # not equal-to-now


def test_interval_is_drift_free_from_anchor_and_ignores_dst():
    spec, anchor = {"every": 6, "unit": "hours"}, U("2026-01-01T00:00")
    assert next_fire("interval", spec, NY, U("2026-03-08T05:59:59"), anchor) == U("2026-03-08T06:00")
    assert next_fire("interval", spec, NY, U("2026-03-08T06:00"), anchor) == U("2026-03-08T12:00")
    assert next_fire("interval", spec, NY, U("2025-12-01T00:00"), anchor) == anchor  # before the anchor


def test_calendar_monthly_variants_and_clamping():
    last = {"monthly": {"day": "last", "time": "23:00"}}
    assert next_n("calendar", last, "UTC", U("2026-01-15T00:00"), 3) == [U("2026-01-31T23:00"), U("2026-02-28T23:00"), U("2026-03-31T23:00")]
    biz = {"monthly": {"day": "last_business", "time": "18:00"}}
    assert next_fire("calendar", biz, "UTC", U("2026-05-01T00:00")) == U("2026-05-29T18:00")  # 31st is Sunday -> Fri 29th
    d31 = {"monthly": {"day": 31, "time": "02:00"}}
    assert next_n("calendar", d31, "UTC", U("2026-04-01T00:00"), 2) == [U("2026-04-30T02:00"), U("2026-05-31T02:00")]
    ny = next_fire("calendar", {"monthly": {"day": 1, "time": "08:00"}}, NY, U("2026-06-15T00:00"))
    assert ny == U("2026-07-01T12:00")  # EDT is UTC-4


def test_calendar_explicit_dates_run_out():
    spec = {"dates": ["2026-12-31T23:00", "2026-12-24T09:00"]}
    assert next_n("calendar", spec, "UTC", U("2026-12-01T00:00"), 5) == [U("2026-12-24T09:00"), U("2026-12-31T23:00")]
    assert next_fire("calendar", spec, "UTC", U("2027-01-01T00:00")) is None


def test_validation_rejects_bad_input_with_clear_messages():
    bad = [("cron", {"expr": "* * * *"}, "5 fields"), ("cron", {"expr": "61 * * * *"}, "invalid cron"),
           ("cron", {"expr": "0 0 0 * * *"}, "5 fields"), ("interval", {"every": 10, "unit": "seconds"}, "at least 60"),
           ("interval", {"every": "x"}, "whole number"), ("interval", {"every": 5, "unit": "weeks"}, "unit"),
           ("calendar", {"monthly": {"day": 40, "time": "02:00"}}, "1-31"), ("calendar", {"monthly": {"day": 1, "time": "2am"}}, "HH:MM"),
           ("calendar", {"dates": ["tomorrow"]}, "ISO"), ("calendar", {}, "monthly"), ("hourly", {}, "kind")]
    for kind, spec, msg in bad:
        with pytest.raises(ValueError, match=msg):
            validate_spec(kind, spec, "UTC")
    with pytest.raises(ValueError, match="unknown time zone"):
        validate_spec("cron", {"expr": "* * * * *"}, "Mars/Olympus")
    validate_spec("cron", {"expr": "*/5 * * * *"}, LON)


def test_blackout_weekend_and_overnight_windows_in_local_time():
    wk = [{"days": ["SAT", "SUN"]}]
    assert in_blackout(wk, U("2026-12-19T12:00"), NY) and not in_blackout(wk, U("2026-12-18T12:00"), NY)
    # Saturday 00:30 New York is still Friday-evening in UTC terms? no: 05:30Z Saturday -> local Sat 00:30 -> blocked
    assert in_blackout(wk, U("2026-12-19T05:30"), NY) and not in_blackout(wk, U("2026-12-19T04:30"), NY)  # Fri 23:30 local
    night = [{"start": "22:00", "end": "06:00"}]  # crosses midnight
    assert in_blackout(night, U("2026-12-18T04:00"), "UTC") and in_blackout(night, U("2026-12-18T23:00"), "UTC")
    assert not in_blackout(night, U("2026-12-18T12:00"), "UTC") and not in_blackout(night, U("2026-12-18T06:00"), "UTC")
    fri_night = [{"days": ["FRI"], "start": "22:00", "end": "06:00"}]  # the window STARTS Friday; spills into Saturday morning
    assert in_blackout(fri_night, U("2026-12-19T03:00"), "UTC") and not in_blackout(fri_night, U("2026-12-18T03:00"), "UTC")
    holiday = [{"from": "2026-12-24", "to": "2026-12-26"}]
    assert in_blackout(holiday, U("2026-12-25T10:00"), "UTC") and not in_blackout(holiday, U("2026-12-27T00:00"), "UTC")


def test_blackout_validation():
    for bad in ([{}], [{"start": "22:00"}], [{"days": ["FUNDAY"]}], [{"from": "12/24"}], [{"start": "x", "end": "y"}]):
        with pytest.raises(ValueError):
            validate_blackouts(bad)
    validate_blackouts([{"days": ["SAT"], "start": "00:00", "end": "23:59"}])
