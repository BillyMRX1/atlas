"""Scheduler times. Expected values were worked out by hand, not taken from the implementation."""
from datetime import datetime, timedelta, timezone

import pytest

from atlas_core.sched import triggers as t

NY = "America/New_York"


def u(s):
    return datetime.fromisoformat(s).replace(tzinfo=timezone.utc)


def cron(e, tz="Asia/Seoul"):
    return {"type": "cron", "expression": e, "timezone": tz}


def between(tr, a, b):
    return [(d.key, d.at.strftime("%m-%dT%H:%M")) for d in t.due_between(tr, u(a), u(b))]


def test_once_in_a_named_zone():
    tr = {"type": "once", "at": "2026-12-24T09:00", "timezone": "Asia/Seoul"}
    assert t.next_due(tr, u("2026-12-20T00:00")) == t.Due("local:2026-12-24T09:00", u("2026-12-24T00:00"))
    assert t.next_due(tr, u("2026-12-24T00:00")) is None
    assert between(tr, "2026-12-23T23:59", "2026-12-24T00:00") == [("local:2026-12-24T09:00", "12-24T00:00")]


def test_interval_follows_anchor_without_drift():
    tr = {"type": "interval", "every_seconds": 900, "anchor": "2026-12-16T09:00", "timezone": "Asia/Seoul"}
    assert t.next_due(tr, u("2026-12-01T00:00")).at == u("2026-12-16T00:00")
    assert t.next_due(tr, u("2026-12-16T00:00")).at == u("2026-12-16T00:15")
    assert t.next_due(tr, u("2027-12-16T00:07")).at == u("2027-12-16T00:15")
    d = t.next_due(tr, u("2026-12-16T00:00"))
    assert d.key == f"utc:{int(d.at.timestamp())}"


def test_weekday_cron_and_leap_day():
    assert between(cron("0 9 * * 1-5"), "2026-12-17T12:00", "2026-12-22T12:00") == [
        ("local:2026-12-18T09:00", "12-18T00:00"), ("local:2026-12-21T09:00", "12-21T00:00"), ("local:2026-12-22T09:00", "12-22T00:00")]
    assert t.next_due(cron("0 0 29 2 *"), u("2026-12-16T00:00")).at == u("2028-02-28T15:00")


def test_spring_gap_runs_once_after_it():
    got = between(cron("30 2 * * *", NY), "2027-03-13T12:00", "2027-03-15T12:00")
    assert [x[1] for x in got] == ["03-14T07:00", "03-15T06:30"]
    assert len({x[0] for x in got}) == 2


def test_autumn_fixed_time_runs_at_the_first_of_two():
    got = between(cron("30 1 * * *", NY), "2027-11-06T12:00", "2027-11-08T12:00")
    assert [x[1] for x in got] == ["11-07T05:30", "11-08T06:30"]
    assert t.next_due(cron("30 1 * * *", NY), u("2027-11-07T05:30")).at == u("2027-11-08T06:30")


def test_autumn_frequent_cron_runs_in_both_hours_with_unique_keys():
    got = between(cron("*/30 * * * *", NY), "2027-11-07T04:59", "2027-11-07T07:00")
    assert [x[1] for x in got] == ["11-07T05:00", "11-07T05:30", "11-07T06:00", "11-07T06:30", "11-07T07:00"]
    assert [x[0][-2:] == "#2" for x in got] == [False, False, True, True, False]
    assert len({x[0] for x in got}) == 5


@pytest.mark.parametrize("tr", [cron("*/20 * * * *", NY), cron("15 1,3 * * *", NY), cron("0 * * * *", "Europe/Berlin"),
                                {"type": "interval", "every_seconds": 3600, "anchor": "2027-01-01T00:00", "timezone": NY}])
def test_next_and_between_agree_for_a_year_around_clock_changes(tr):
    a, b = u("2027-03-01T00:00"), u("2027-11-20T00:00")
    many = t.due_between(tr, a, b, limit=100000)
    assert len({d.key for d in many}) == len(many) and [d.at for d in many] == sorted(d.at for d in many)
    cur, seen = a, []
    while len(seen) < 60:
        d = t.next_due(tr, cur)
        seen.append(d)
        cur = d.at
    assert seen == many[:60]
    for day in ("2027-03-14", "2027-11-07", "2027-10-31"):
        lo, hi = u(f"{day}T00:00"), u(f"{day}T00:00") + timedelta(days=1)
        assert t.due_between(tr, lo, hi) == [d for d in many if lo < d.at <= hi]


def test_limit_keeps_the_oldest():
    got = t.due_between(cron("* * * * *"), u("2026-12-16T00:00"), u("2026-12-17T00:00"), limit=3)
    assert [d.at.minute for d in got] == [1, 2, 3]


@pytest.mark.parametrize("bad", [
    {}, {"type": "x"}, {"type": "once"}, {"type": "once", "at": "2026-12-24T09:00+09:00"}, {"type": "once", "at": "tomorrow"},
    {"type": "once", "at": "2026-12-24T09:00", "extra": 1}, {"type": "interval", "every_seconds": 59, "anchor": "2026-12-16T09:00"},
    {"type": "interval", "every_seconds": True, "anchor": "2026-12-16T09:00"}, {"type": "interval", "every_seconds": 60},
    cron("* * * * * *"), cron("@daily"), cron("0 0 31 2 *"), cron("61 * * * *"), cron("0 9 * * *", "Mars/Base"), cron("0 9 * * *", "../etc"), cron(5)])
def test_bad_triggers_are_refused(bad):
    with pytest.raises(t.TriggerError):
        t.validate(bad)


@pytest.mark.parametrize("tr,text", [
    ({"type": "once", "at": "2026-12-24T09:00"}, "once on 2026-12-24 at 09:00 (UTC)"),
    ({"type": "interval", "every_seconds": 900, "anchor": "2026-12-16T09:00"}, "every 15 minutes"),
    (cron("0 7 * * *"), "every day at 07:00 (Asia/Seoul)"), (cron("0 7 * * 1"), "every Monday at 07:00 (Asia/Seoul)"),
    (cron("0 9 * * 1-5"), "weekdays at 09:00 (Asia/Seoul)"), (cron("*/7 3 * * *"), "cron '*/7 3 * * *' (Asia/Seoul)")])
def test_descriptions(tr, text):
    assert t.describe(tr) == text
