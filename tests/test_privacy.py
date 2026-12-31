"""Privacy behavior and the per-group `close_after_sunset_minutes` (issue #2).

Runs without AppDaemon: if it isn't importable, a minimal stub of
``appdaemon.plugins.hass.hassapi.Hass`` is installed first. The end-to-end
tests drive the real ``initialize()``/``evaluate()`` with the shipped
``blinds_climate.yaml`` against a fake clock and fake sunrise/sunset times.
"""

import datetime as dt
import os
import sys
import types

import pytest
import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

try:  # pragma: no cover - depends on the environment
    import appdaemon.plugins.hass.hassapi  # noqa: F401
except ImportError:  # pragma: no cover
    hassapi = types.ModuleType("appdaemon.plugins.hass.hassapi")

    class Hass:  # minimal base; FakeApp overrides everything it uses
        pass

    hassapi.Hass = Hass
    for name in ("appdaemon", "appdaemon.plugins", "appdaemon.plugins.hass"):
        sys.modules.setdefault(name, types.ModuleType(name))
    sys.modules["appdaemon.plugins.hass.hassapi"] = hassapi

from blinds_climate import BlindsClimate  # noqa: E402

TZ = dt.timezone(dt.timedelta(hours=-7))  # BC, permanent UTC-7
T = dt.time

LIVING = ["cover.living_room_large_window_shade", "cover.living_room_small_window"]
OFFICE = ["cover.office_large_window_shades", "cover.office_small_window"]
KITCHEN = ["cover.kitchen_left_window", "cover.kitchen_right_window",
           "cover.basement_game_area_small_window"]

# Approximate Sun Peaks times (local, UTC-7).
WINTER = {"date": dt.date(2026, 12, 30), "sunrise": T(8, 40), "sunset": T(17, 0)}
SUMMER = {"date": dt.date(2027, 6, 21), "sunrise": T(5, 0), "sunset": T(21, 15)}


def _shipped_args():
    with open(os.path.join(ROOT, "blinds_climate.yaml"), encoding="utf-8") as f:
        return yaml.safe_load(f)["blinds_climate"]


def _lr_args(minutes):
    """Shipped config with the living room's offset overridden. The offset
    logic (no-op window, after-midnight close) is tested with 180 so it
    crosses midnight in summer; the shipped value is tested separately."""
    args = _shipped_args()
    for g in args["groups"]:
        if g["name"] == "living_room":
            g["close_after_sunset_minutes"] = minutes
    return args


A180 = _lr_args(180)


def _at(season, hh, mm, day=0):
    d = season["date"] + dt.timedelta(days=day)
    return dt.datetime.combine(d, T(hh, mm), TZ)


class FixtureSun:
    """Fixed sunrise/sunset clock times every day (fixed UTC-7)."""

    tz = TZ

    def __init__(self, season):
        self.season = season

    def event(self, which, now, days_offset=0):
        d = now.astimezone(self.tz).date() + dt.timedelta(days=days_offset)
        return dt.datetime.combine(d, self.season[which], self.tz)


class FakeApp(BlindsClimate):
    """BlindsClimate with the AppDaemon API replaced by an in-memory HA.

    `season` is a fixture dict (fixed sun times) or any object with
    `tz` and `event(which, now, days_offset)`, e.g. the real AppDaemon
    scheduler wrapper in test_scheduler_sun.py.
    """

    def __init__(self, season, now, args=None, away=False, elevation=None):
        self.args = args if args is not None else _shipped_args()
        self.sun = FixtureSun(season) if isinstance(season, dict) else season
        self.calls = []
        self.logs = []
        self.states = {
            self.args["away_entity"]: "on" if away else "off",
            "sun.sun": {"state": "", "elevation": 0.0, "azimuth": 230.0},
        }
        self.set_now(now, elevation)
        self.initialize()

    # --- AppDaemon API stubs ---
    def run_every(self, *a, **k): pass
    def listen_state(self, *a, **k): pass
    def get_history(self, *a, **k): return []
    def log(self, msg, *a, **k): self.logs.append(msg % a if a else msg)
    def time(self): return self.now.astimezone(self.sun.tz).time()
    def datetime(self, aware=False): return self.now

    def sunrise(self, aware=False, today=False, days_offset=0):
        assert today, "must ask for today's sunrise"
        return self.sun.event("sunrise", self.now, days_offset)

    def sunset(self, aware=False, today=False, days_offset=0):
        assert today, "must ask for today's sunset (next_setting jumps a day)"
        return self.sun.event("sunset", self.now, days_offset)

    def call_service(self, service, **kw):
        if service.startswith("cover/"):
            action = service.split("_")[0].split("/")[1]  # open / close
            self.calls.append((action, kw["entity_id"]))
            self.states[kw["entity_id"]] = "open" if action == "open" else "closed"
        return {}

    def get_state(self, entity, attribute=None):
        s = self.states.get(entity)
        if isinstance(s, dict):
            if attribute == "all":
                return {"state": s.get("state"), "attributes": s}
            if attribute:
                return s.get(attribute)
            return s.get("state")
        if attribute:
            return None
        return s

    # --- helpers ---
    def set_now(self, now, elevation=None):
        """Move the clock; elevation defaults to +/-10 from today's events."""
        self.now = now
        if elevation is None:
            up = (self.sun.event("sunrise", now) <= now
                  < self.sun.event("sunset", now))
            elevation = 10.0 if up else -10.0
        self.states["sun.sun"]["elevation"] = elevation

    def tick(self, now, elevation=None):
        self.calls.clear()
        self.set_now(now, elevation)
        self.evaluate()

    def actions_for(self, covers):
        return {a for (a, c) in self.calls if c in covers}


def _bare():
    """Instance for unit-testing _decide (no initialize)."""
    return BlindsClimate.__new__(BlindsClimate)


# ---------------------------------------------------------------------------
# Shipped config
# ---------------------------------------------------------------------------
def test_shipped_config_groups():
    groups = {g["name"]: g for g in _shipped_args()["groups"]}
    assert "living_office" not in groups
    lr, off, kit = groups["living_room"], groups["office"], groups["kitchen"]
    assert (lr["home_behavior"], lr["away_behavior"]) == ("privacy", "climate")
    assert lr["close_after_sunset_minutes"] == 30
    assert sorted(lr["covers"]) == sorted(LIVING)
    assert (off["home_behavior"], off["away_behavior"]) == ("manual", "climate")
    assert sorted(off["covers"]) == sorted(OFFICE)
    # Kitchen unchanged: privacy, closes at sun-down (no offset).
    assert kit["home_behavior"] == "privacy"
    assert not kit.get("close_after_sunset_minutes")
    assert "privacy_close_elevation" not in _shipped_args()


# ---------------------------------------------------------------------------
# _decide (unit)
# ---------------------------------------------------------------------------
def test_decide_privacy_default_closes_at_sun_down():
    assert _bare()._decide("privacy", False, False, None)[0] == "close"


def test_decide_privacy_holds_in_sunset_window_when_sun_down():
    assert _bare()._decide("privacy", False, False, None, sunset_hold=True)[0] is None


def test_decide_privacy_holds_in_sunset_window_even_if_sun_up():
    """The hold is checked before the open path, not only when sun is down."""
    assert _bare()._decide("privacy", True, False, None, sunset_hold=True)[0] is None
    assert _bare()._decide("privacy", True, False, None, False,
                           sunset_hold=True)[0] is None


# ---------------------------------------------------------------------------
# Regression: clock and elevation set independently (review of 71af917)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("elevation", [0.3, 2.0, -0.3, -10.0])
@pytest.mark.parametrize("hh, mm", [(17, 0), (17, 10), (18, 30), (19, 59)])
def test_fresh_start_in_sunset_window_never_moves_living_room(hh, mm, elevation):
    """Inside sunset..sunset+180 the living room gets NO command, whatever HA's
    (possibly stale) elevation says -- e.g. 17:10 with elevation +0.3."""
    app = FakeApp(WINTER, _at(WINTER, hh, mm), args=A180, elevation=elevation)
    assert app.actions_for(LIVING) == set()
    assert app.actions_for(OFFICE) == set()


def test_stale_positive_elevation_after_sunset_does_not_reopen_manual_close():
    app = FakeApp(WINTER, _at(WINTER, 16, 50), args=A180, elevation=1.0)
    assert app.actions_for(LIVING) == {"open"}
    for c in LIVING:                     # someone closes them by hand
        app.states[c] = "closed"
    app.tick(_at(WINTER, 17, 10), elevation=0.3)   # stale sample after sunset
    assert app.actions_for(LIVING) == set()
    app.tick(_at(WINTER, 17, 20), elevation=-2.0)
    assert app.actions_for(LIVING) == set()


def test_kitchen_offset_zero_still_follows_elevation_only():
    """Kitchen keeps today's behaviour: elevation alone decides."""
    app = FakeApp(WINTER, _at(WINTER, 17, 10), elevation=0.3)
    assert app.actions_for(KITCHEN) == {"open"}
    app = FakeApp(WINTER, _at(WINTER, 16, 57), elevation=-0.2)
    assert app.actions_for(KITCHEN) == {"close"}


# ---------------------------------------------------------------------------
# evaluate(), winter evening (sunset 17:00)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "hh, mm, kitchen, living",
    [
        (16, 0, {"open"}, {"open"}),    # sun up
        (17, 5, {"close"}, set()),      # just after sunset
        (18, 0, {"close"}, set()),      # offset 180: sunset + 1 h -> no-op
        (19, 55, {"close"}, set()),     # sunset + 2 h 55
        (20, 5, {"close"}, {"close"}),  # sunset + 3 h 05 -> close
        (23, 0, {"close"}, {"close"}),
    ],
)
def test_winter_fresh_start(hh, mm, kitchen, living):
    """Also covers a restart mid-evening: the rule is evaluated from scratch."""
    app = FakeApp(WINTER, _at(WINTER, hh, mm), args=A180)
    assert app.actions_for(KITCHEN) == kitchen
    assert app.actions_for(LIVING) == living
    assert app.actions_for(OFFICE) == set()


def test_elevation_below_zero_just_before_astral_sunset_is_not_yesterday():
    """Elevation crosses 0 a few minutes before astral sunset (-0.833 deg).
    That gap must count from TODAY's sunset, not yesterday's (which would
    make the 180-min close look long overdue and close immediately)."""
    app = FakeApp(WINTER, _at(WINTER, 16, 57), args=A180, elevation=-0.2)
    assert app.actions_for(KITCHEN) == {"close"}
    assert app.actions_for(LIVING) == set()


@pytest.mark.parametrize("args, living_close", [
    (None, (17, 30)),   # shipped: 30 min after the 17:00 sunset
    (A180, (20, 0)),
])
def test_winter_night_sequence(args, living_close):
    app = FakeApp(WINTER, _at(WINTER, 15, 0), args=args)
    assert app.actions_for(LIVING) == {"open"}
    first_close = {}
    opened_overnight = []
    t = _at(WINTER, 15, 10)
    end = _at(WINTER, 10, 0, day=1)
    while t <= end:
        app.tick(t)
        for name, covers in (("kitchen", KITCHEN), ("living", LIVING)):
            acts = app.actions_for(covers)
            if "close" in acts:
                first_close.setdefault(name, t)
            if "open" in acts:
                opened_overnight.append((name, t))
        assert app.actions_for(OFFICE) == set()
        t += dt.timedelta(minutes=10)
    assert first_close["kitchen"] == _at(WINTER, 17, 0)
    assert first_close["living"] == _at(WINTER, *living_close)
    # Both reopen once, at sunrise (08:40, after the 07:00 floor).
    assert opened_overnight == [("kitchen", _at(WINTER, 8, 40, day=1)),
                                ("living", _at(WINTER, 8, 40, day=1))]


# ---------------------------------------------------------------------------
# evaluate(), summer (sunset 21:15): the close crosses midnight
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "hh, mm, day, living",
    [
        (21, 20, 0, set()),        # just after sunset
        (23, 0, 0, set()),         # sunset + 1 h 45
        (0, 10, 1, set()),         # sunset + 2 h 55 (after midnight)
        (0, 30, 1, {"close"}),     # sunset + 3 h 15 -> close
        (3, 0, 1, {"close"}),      # restart at 03:00 -> closed
        (6, 0, 1, {"close"}),      # sun up but before the 07:00 floor
        (7, 10, 1, {"open"}),      # after the floor -> open
    ],
)
def test_summer_fresh_start(hh, mm, day, living):
    app = FakeApp(SUMMER, _at(SUMMER, hh, mm, day=day), args=A180)
    assert app.actions_for(LIVING) == living
    assert app.actions_for(OFFICE) == set()


def test_summer_night_sequence():
    app = FakeApp(SUMMER, _at(SUMMER, 20, 0), args=A180)
    assert app.actions_for(LIVING) == {"open"}
    events = []
    t = _at(SUMMER, 20, 10)
    end = _at(SUMMER, 9, 0, day=1)
    while t <= end:
        app.tick(t)
        for act in sorted(app.actions_for(LIVING)):
            events.append((act, t))
        t += dt.timedelta(minutes=10)
    # Closes at 00:20 (first tick >= 00:15), stays closed through 03:00 and
    # the 05:00 sunrise, opens at 07:00 (the floor).
    assert events == [("close", _at(SUMMER, 0, 20, day=1)),
                      ("open", _at(SUMMER, 7, 0, day=1))]


@pytest.mark.parametrize(
    "hh, mm, living",
    [
        (17, 5, set()),         # sunset + 5 min -> hold
        (17, 25, set()),        # sunset + 25 min -> hold
        (17, 35, {"close"}),    # sunset + 35 min -> close
        (23, 0, {"close"}),
    ],
)
def test_shipped_winter_fresh_start(hh, mm, living):
    """Shipped config: the living room closes 30 min after sunset."""
    app = FakeApp(WINTER, _at(WINTER, hh, mm))
    assert app.actions_for(LIVING) == living
    assert app.actions_for(OFFICE) == set()


def test_shipped_summer_night_sequence():
    """Shipped config in summer: closes 21:50 (first tick >= 21:15 + 30),
    opens at the 07:00 floor."""
    app = FakeApp(SUMMER, _at(SUMMER, 20, 0))
    events = []
    t = _at(SUMMER, 20, 10)
    while t <= _at(SUMMER, 9, 0, day=1):
        app.tick(t)
        events += [(a, t) for a in sorted(app.actions_for(LIVING))]
        t += dt.timedelta(minutes=10)
    assert events == [("close", _at(SUMMER, 21, 50)),
                      ("open", _at(SUMMER, 7, 0, day=1))]


def test_away_mode_ignores_offset():
    """Away = climate for the living room; the privacy offset doesn't apply."""
    app = FakeApp(WINTER, _at(WINTER, 18, 0), away=True)
    assert not any("waiting for close_after_sunset" in m for m in app.logs)
