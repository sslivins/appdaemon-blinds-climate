"""Manual cover positions survive polling until the next automatic target."""

import pytest

from test_privacy import FakeApp, LIVING, WINTER, _at


@pytest.mark.parametrize("position", [40, 100])
def test_manual_raise_after_evening_close_survives_until_morning(position):
    app = FakeApp(WINTER, _at(WINTER, 16, 0))
    app.tick(_at(WINTER, 17, 35))
    assert app.actions_for(LIVING) == {"close"}
    cover = LIVING[0]
    app.states[cover] = {"state": "open", "current_position": position}
    for hh, mm, day in [(18, 0, 0), (20, 0, 0), (0, 10, 1), (8, 0, 1)]:
        app.tick(_at(WINTER, hh, mm, day=day))
        assert app.actions_for(LIVING) == set()
        assert app.states[cover]["current_position"] == position
    app.tick(_at(WINTER, 8, 45, day=1))
    assert ("open", LIVING[1]) in app.calls
    if position < 99:
        assert ("open", cover) in app.calls


def test_manual_close_after_morning_open_survives_until_evening():
    app = FakeApp(WINTER, _at(WINTER, 9, 0))
    for cover in LIVING:
        app.states[cover] = "closed"
    for hh, mm in [(10, 0), (14, 0), (17, 10)]:
        app.tick(_at(WINTER, hh, mm))
        assert app.actions_for(LIVING) == set()
    # Put one at a partial position just before the next scheduled close.
    app.states[LIVING[0]] = {"state": "open", "current_position": 40}
    app.tick(_at(WINTER, 17, 35))
    assert app.calls.count(("close", LIVING[0])) == 1
    assert ("close", LIVING[1]) not in app.calls


def test_reload_preserves_manual_position_then_resumes_next_schedule():
    app = FakeApp(WINTER, _at(WINTER, 18, 0))
    for cover in LIVING:
        app.states[cover] = {"state": "open", "current_position": 40}
    app.calls.clear()
    app.initialize()
    assert app.actions_for(LIVING) == set()
    app.tick(_at(WINTER, 20, 0))
    assert app.actions_for(LIVING) == set()
    app.tick(_at(WINTER, 8, 45, day=1))
    assert app.actions_for(LIVING) == {"open"}
    app.tick(_at(WINTER, 17, 35, day=1))
    assert app.actions_for(LIVING) == {"close"}


def test_failed_service_does_not_consume_next_adjustment(monkeypatch):
    app = FakeApp(WINTER, _at(WINTER, 16, 0))
    original = app.call_service

    def fail(service, **kwargs):
        raise RuntimeError("service unavailable")

    monkeypatch.setattr(app, "call_service", fail)
    with pytest.raises(RuntimeError, match="service unavailable"):
        app.tick(_at(WINTER, 17, 35))
    monkeypatch.setattr(app, "call_service", original)
    app.tick(_at(WINTER, 17, 40))
    assert app.actions_for(LIVING) == {"close"}
