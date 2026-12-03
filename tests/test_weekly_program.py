"""Offline tests for the Cube S schedule and its Home Assistant polling."""

import asyncio
from datetime import timedelta
import importlib
from pathlib import Path
import sys
import types

import pytest

ROOT = Path(__file__).resolve().parents[1] / "custom_components/ariston_cube"
PACKAGE = "_ariston_cube_testpkg"
if PACKAGE not in sys.modules:
    pkg = types.ModuleType(PACKAGE)
    pkg.__path__ = [str(ROOT)]
    sys.modules[PACKAGE] = pkg

weekly = importlib.import_module(PACKAGE + ".weekly_program")
api = importlib.import_module(PACKAGE + ".api")


def sample():
    return {"ChZn1": {"plans": [
        {"days": [0, 6], "slices": [
            {"from": 1080, "temp": 0},
            {"from": 420, "temp": 1},
            {"from": 0, "temp": 0},
        ]},
        {"days": [1, 2], "slices": [
            {"from": 360, "temp": 1},
            {"from": 1320, "temp": 0},
        ]},
        {"days": [3, 4, 5], "slices": [
            {"from": 480, "temp": 1},
            {"from": 1020, "temp": 0},
        ]},
    ]}}


def test_three_plans_cover_week_and_sorted_slices():
    parsed = weekly.parse_weekly_program(sample())
    assert parsed["plan_count"] == 3
    assert len(parsed["days"]) == 7
    assert weekly.daily_description(parsed["days"]["Domenica"]) == (
        "00:00 Economy · 07:00 Comfort · 18:00 Economy"
    )
    assert weekly.daily_description(parsed["days"]["Lunedì"]) == (
        "06:00 Comfort · 22:00 Economy"
    )
    assert weekly.daily_description(parsed["days"]["Sabato"]) == (
        "00:00 Economy · 07:00 Comfort · 18:00 Economy"
    )


def test_incomplete_week_preserves_missing_days_as_none():
    parsed = weekly.parse_weekly_program({
        "ChZn1": {"plans": [{"days": [0], "slices": [{"from": 0, "temp": 0}]}]}
    })
    assert parsed["days"]["Lunedì"] is None
    assert weekly.daily_description(parsed["days"]["Lunedì"]) is None


@pytest.mark.parametrize("bad", [
    {},
    {"ChZn1": {}},
    {"ChZn1": {"plans": []}},
    {"ChZn1": {"plans": [{"days": [7], "slices": [{"from": 0, "temp": 0}]}]}},
    {"ChZn1": {"plans": [{"days": [True], "slices": [{"from": 0, "temp": 0}]}]}},
    {"ChZn1": {"plans": [{"days": [0], "slices": [{"from": 1440, "temp": 0}]}]}},
    {"ChZn1": {"plans": [{"days": [0], "slices": [{"from": 10, "temp": 2}]}]}},
    {"ChZn1": {"plans": [{"days": [0], "slices": [{"from": 0, "temp": 0},
                                                 {"from": 0, "temp": 1}]}]}},
    {"ChZn1": {"plans": [{"days": [0], "slices": []}]}},
    {"ChZn1": {"plans": [
        {"days": [0], "slices": [{"from": 0, "temp": 0}]},
        {"days": [0], "slices": [{"from": 120, "temp": 1}]},
    ]}},
])
def test_rejects_malformed_or_conflicting_schedule(bad):
    with pytest.raises(ValueError):
        weekly.parse_weekly_program(bad)


def test_weekly_schedule_platform_is_read_only_and_infrequent():
    schedule_source = (ROOT / "schedule_coordinator.py").read_text()
    sensor_source = (ROOT / "sensor.py").read_text()
    assert "timedelta(hours=3)" in schedule_source
    assert "AristonWeeklySchedule" in sensor_source
    assert "get_or_create_weekly_coordinator" in sensor_source
    assert "entry.async_create_background_task" in schedule_source
    assert "async_read_weekly_program" in schedule_source
    assert "async_set_" not in (ROOT / "weekly_program.py").read_text()


@pytest.mark.parametrize(("error", "remaining", "first_retry", "later_retry"), [
    (api.AristonConnectionError("Ariston HTTP 429 at weekly_program"), 600, 601, 601),
    (api.AristonCooldownError("Ariston HTTP 429 cooldown active"), 2.5, 3.5, 3.5),
    (api.AristonConnectionError("Ariston TimeoutError at weekly_program"), 0, 300, 900),
    (api.AristonResponseError("Non-JSON cloud reply at weekly_program"), 0, 300, None),
    ({}, 0, 300, None),  # A malformed schedule gets one early retry at startup.
])
def test_weekly_schedule_retries_initial_read_then_resumes_normal_polling(
    monkeypatch, error, remaining, first_retry, later_retry
):
    class Coordinator:
        __class_getitem__ = classmethod(lambda cls, _: cls)

        def __init__(self, hass, logger, *, name, update_interval):
            self.update_interval = update_interval
            self.data = None
            self.last_update_success = True

    class UpdateFailed(Exception):
        def __init__(self, message, *, retry_after=None):
            super().__init__(message)
            self.retry_after = retry_after

    ha_coordinator = types.ModuleType("homeassistant.helpers.update_coordinator")
    ha_coordinator.DataUpdateCoordinator = Coordinator
    ha_coordinator.UpdateFailed = UpdateFailed
    monkeypatch.setitem(sys.modules, ha_coordinator.__name__, ha_coordinator)
    spec = importlib.util.spec_from_file_location(
        PACKAGE + ".schedule_recovery_test", ROOT / "schedule_coordinator.py"
    )
    schedule = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(schedule)

    class Client:
        rate_limit = types.SimpleNamespace(remaining_seconds=lambda: remaining)
        reply = error

        async def async_read_weekly_program(self, plant_id):
            if isinstance(self.reply, Exception):
                raise self.reply
            return self.reply

    client = Client()
    main = types.SimpleNamespace(client=client, plant_id="test", plant_name="Cube S")
    coordinator = schedule.AristonWeeklyCoordinator(None, main)
    detail = str(error) if isinstance(error, Exception) else "Missing zone 1 weekly programme"
    with pytest.raises(UpdateFailed, match=detail) as exc:
        asyncio.run(coordinator._async_update_data())
    assert exc.value.retry_after == first_retry

    coordinator.last_update_success = False
    with pytest.raises(UpdateFailed) as exc:
        asyncio.run(coordinator._async_update_data())
    assert exc.value.retry_after == later_retry

    client.reply = sample()
    coordinator.data = asyncio.run(coordinator._async_update_data())
    coordinator.last_update_success = True
    assert coordinator.data == weekly.parse_weekly_program(sample())
    assert coordinator.update_interval == timedelta(hours=3)

    client.reply = error
    with pytest.raises(UpdateFailed) as exc:
        asyncio.run(coordinator._async_update_data())
    assert exc.value.retry_after == later_retry


def test_calendar_expands_all_three_weekly_plans_with_previous_day_carry():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    program = weekly.parse_weekly_program(sample())
    tz = ZoneInfo("Europe/Rome")
    # Mon 2026-10-26: current plan begins 06:00 Comfort, previous day's
    # last slice is 18:00 Economy. Fill 00:00-06:00 with Sunday Economy.
    start = datetime(2026, 10, 26, 0, 0, tzinfo=tz)
    end = datetime(2026, 10, 27, 0, 0, tzinfo=tz)
    events = weekly.calendar_intervals(program, start, end, tz)
    assert [(e["start"].strftime("%H:%M"), e["end"].strftime("%H:%M"),
             e["preset"]) for e in events] == [
        ("00:00", "06:00", "Economy"),
        ("06:00", "22:00", "Comfort"),
        ("22:00", "00:00", "Economy"),
    ]


def test_calendar_never_fills_missing_weekdays_with_guesses():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    parsed = weekly.parse_weekly_program({
        "ChZn1": {"plans": [{"days": [0], "slices": [
            {"from": 0, "temp": 1}
        ]}]}
    })
    tz = ZoneInfo("Europe/Rome")
    events = weekly.calendar_intervals(
        parsed, datetime(2026, 10, 26, tzinfo=tz),
        datetime(2026, 10, 27, tzinfo=tz), tz,
    )
    assert events == []
