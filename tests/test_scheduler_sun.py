"""Privacy sunset offset against the REAL AppDaemon scheduler sun APIs.

`ADAPI.sunrise/sunset(aware, today, days_offset)` just await
`self.AD.sched.sunrise/sunset(...)`. These tests drive that real
`appdaemon.scheduler.Scheduler` (time-travel mode: `real_time=False`,
`sched.now` set per tick) at Sun Peaks' coordinates, so the today/yesterday
date selection, the after-midnight close and DST mornings are checked with
real astral sun times rather than fixtures.

Skipped when AppDaemon isn't installed (run them in the appdaemon image).
"""

import asyncio
import datetime as dt
from types import SimpleNamespace

import pytest

sched_mod = pytest.importorskip("appdaemon.scheduler")
pytz = pytest.importorskip("pytz")

from test_privacy import A180, FakeApp, KITCHEN, LIVING, OFFICE  # noqa: E402

# appdaemon.bdl appdaemon.yaml
LAT, LON = 50.8845534239987, -119.863305760248
# BC is on permanent UTC-7 (Etc/GMT+7 is UTC-7). The stock image's
# America/Vancouver data predates that change, so use an explicit zone.
BC = "Etc/GMT+7"
# A DST-observing Pacific zone, for the two DST-change mornings.
PACIFIC_DST = "America/Los_Angeles"


class ADSun:
    """Sun events from the real AppDaemon 4.5 Scheduler."""

    def __init__(self, tzname):
        self.tz = pytz.timezone(tzname)
        s = sched_mod.Scheduler.__new__(sched_mod.Scheduler)
        s.AD = SimpleNamespace(tz=self.tz, latitude=LAT, longitude=LON,
                               real_time=False)
        s.init_sun()
        self.sched = s

    def event(self, which, now, days_offset=0):
        self.sched.now = now.astimezone(pytz.utc)
        fn = getattr(self.sched, which)  # the coroutine ADAPI awaits
        return asyncio.run(fn(aware=True, today=True, days_offset=days_offset))

    def local(self, d, hh, mm):
        return self.tz.localize(dt.datetime.combine(d, dt.time(hh, mm)))


def _night(sun, start, end, step_min=5, args=A180):
    """Tick the app from `start` to `end` (UTC steps); return cover events.
    Defaults to a 180-min living room offset so the summer close crosses
    midnight; pass args=None for the shipped config."""
    app = FakeApp(sun, start, args=args)
    events = {"kitchen": [], "living": [], "office": []}
    t = start
    while t <= end:
        app.tick(t)
        for name, covers in (("kitchen", KITCHEN), ("living", LIVING),
                             ("office", OFFICE)):
            for act in sorted(app.actions_for(covers)):
                events[name].append((act, t))
        t = (t.astimezone(pytz.utc) + dt.timedelta(minutes=step_min)).astimezone(sun.tz)
    return app, events


def _first_tick_at_or_after(start, target, step_min=5):
    t = start.astimezone(pytz.utc)
    target = target.astimezone(pytz.utc)
    while t < target:
        t += dt.timedelta(minutes=step_min)
    return t


def _hm(t, tz):
    lt = t.astimezone(tz)
    return lt.hour * 60 + lt.minute


# ---------------------------------------------------------------------------
# Date selection with the real scheduler
# ---------------------------------------------------------------------------
def test_last_sunset_selection_winter():
    sun = ADSun(BC)
    d = dt.date(2026, 12, 30)
    app = FakeApp(sun, sun.local(d, 12, 0))
    today_set = sun.event("sunset", sun.local(d, 12, 0))
    assert today_set.astimezone(sun.tz).date() == d
    assert 16 * 60 + 30 <= _hm(today_set, sun.tz) <= 17 * 60 + 30
    # Daytime and evening: today's sunset.
    for hh, mm in ((12, 0), (16, 55), (19, 0), (23, 55)):
        now = sun.local(d, hh, mm)
        app.now = now
        assert app._last_sunset(now) == sun.event("sunset", now)
    # After midnight, before sunrise: YESTERDAY's sunset (not tonight's).
    for hh, mm in ((0, 5), (2, 0), (7, 0)):
        now = sun.local(d + dt.timedelta(days=1), hh, mm)
        app.now = now
        last = app._last_sunset(now)
        assert last.astimezone(sun.tz).date() == d
        assert abs((last - today_set).total_seconds()) < 120


def test_last_sunset_selection_summer_after_midnight():
    sun = ADSun(BC)
    d = dt.date(2027, 6, 21)
    evening = sun.local(d, 23, 0)
    app = FakeApp(sun, evening)
    set_d = sun.event("sunset", evening)
    assert set_d.astimezone(sun.tz).date() == d
    assert 21 * 60 <= _hm(set_d, sun.tz) <= 21 * 60 + 40
    after_midnight = sun.local(d + dt.timedelta(days=1), 0, 10)
    app.now = after_midnight
    assert app._last_sunset(after_midnight).astimezone(sun.tz).date() == d


# ---------------------------------------------------------------------------
# Whole nights with real sun times
# ---------------------------------------------------------------------------
def _assert_night(sun, d, events, floor=dt.time(7, 0), minutes=180):
    """Shared checks: kitchen closes at sunset, living at sunset+minutes (one
    command each), nothing in between, both open once in the morning at
    max(sunrise, 07:00), office never moves."""
    start = sun.local(d, 15, 0)
    set_d = sun.event("sunset", start)
    nxt = sun.local(d + dt.timedelta(days=1), 12, 0)
    rise_n = sun.event("sunrise", nxt)
    open_at = max(rise_n, sun.local(d + dt.timedelta(days=1), floor.hour, floor.minute))

    assert events["office"] == []
    assert events["kitchen"] == [
        ("close", _first_tick_at_or_after(start, set_d)),
        ("open", _first_tick_at_or_after(start, open_at)),
    ]
    living_close = _first_tick_at_or_after(start, set_d + dt.timedelta(minutes=minutes))
    assert events["living"] == [
        ("close", living_close),
        ("open", _first_tick_at_or_after(start, open_at)),
    ]
    return living_close


def test_winter_night_real_sun():
    sun = ADSun(BC)
    d = dt.date(2026, 12, 30)
    _, ev = _night(sun, sun.local(d, 15, 0), sun.local(d + dt.timedelta(days=1), 11, 0))
    close = _assert_night(sun, d, ev)
    lc = close.astimezone(sun.tz)
    assert lc.date() == d and 19 * 60 + 45 <= _hm(lc, sun.tz) <= 20 * 60 + 20


def test_winter_night_real_sun_shipped_config():
    """Shipped living room offset (30 min): 2026-12-30 sunset ~17:02, so
    the close is ~17:32 Sun Peaks time."""
    sun = ADSun(BC)
    d = dt.date(2026, 12, 30)
    _, ev = _night(sun, sun.local(d, 15, 0), sun.local(d + dt.timedelta(days=1), 11, 0),
                   args=None)
    close = _assert_night(sun, d, ev, minutes=30)
    lc = close.astimezone(sun.tz)
    assert lc.date() == d and 17 * 60 + 20 <= _hm(lc, sun.tz) <= 17 * 60 + 50


def test_summer_night_real_sun_close_after_midnight():
    sun = ADSun(BC)
    d = dt.date(2027, 6, 21)
    _, ev = _night(sun, sun.local(d, 15, 0), sun.local(d + dt.timedelta(days=1), 9, 0))
    close = _assert_night(sun, d, ev)
    lc = close.astimezone(sun.tz)
    # ~00:15 the NEXT day; nothing at 03:00 or at the ~05:00 sunrise; opens
    # at the 07:00 floor (asserted in _assert_night).
    assert lc.date() == d + dt.timedelta(days=1)
    assert 0 <= _hm(lc, sun.tz) <= 40
    rise = sun.event("sunrise", sun.local(d + dt.timedelta(days=1), 12, 0))
    assert _hm(rise, sun.tz) < 7 * 60


@pytest.mark.parametrize("d", [dt.date(2027, 3, 13),   # spring forward 03-14
                               dt.date(2027, 11, 6)])  # fall back 11-07
def test_dst_change_nights(d):
    sun = ADSun(PACIFIC_DST)
    _, ev = _night(sun, sun.local(d, 15, 0), sun.local(d + dt.timedelta(days=1), 11, 0))
    _assert_night(sun, d, ev)


@pytest.mark.parametrize("hh, mm", [(0, 30), (1, 30), (3, 0), (6, 30)])
@pytest.mark.parametrize("d", [dt.date(2027, 3, 13), dt.date(2027, 11, 6)])
def test_dst_mornings_restart_counts_from_previous_sunset(d, hh, mm):
    """A restart in the small hours of a DST-change morning picks the
    previous evening's sunset; the living room is past its close and
    closes (it is dark, before the floor/sunrise)."""
    sun = ADSun(PACIFIC_DST)
    nd = d + dt.timedelta(days=1)
    now = sun.local(nd, hh, mm)
    app = FakeApp(sun, now)
    assert app._last_sunset(now).astimezone(sun.tz).date() == d
    assert app.actions_for(LIVING) == {"close"}
    assert app.actions_for(KITCHEN) == {"close"}
