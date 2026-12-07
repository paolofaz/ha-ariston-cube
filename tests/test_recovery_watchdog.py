"""Offline watchdog policy and lifecycle tests; no cloud traffic or HA install."""

from __future__ import annotations

import asyncio
import importlib
from pathlib import Path
import sys
import types

import pytest

ROOT = Path(__file__).resolve().parents[1] / "custom_components/ariston_cube"
PACKAGE = "_ariston_cube_recovery_tests"
pkg = types.ModuleType(PACKAGE)
pkg.__path__ = [str(ROOT)]
sys.modules[PACKAGE] = pkg
policy = importlib.import_module(PACKAGE + ".recovery_policy")


def test_policy_threshold_and_rolling_budget():
    assert not policy.may_reload(None, 9999, [], 100000)
    assert not policy.may_reload(100, 3699, [], 100000)
    assert policy.may_reload(100, 3700, [], 100000)
    assert not policy.may_reload(100, 3700, [92801], 100000)
    assert policy.may_reload(100, 3700, [92800], 100000)
    assert not policy.may_reload(100, 3700, [20000, 40000, 70000], 100000)
    assert policy.may_reload(100, 3700, [13600, 40000, 70000], 100000)
    assert not policy.may_reload(100, 3700, [101000], 100000)


@pytest.fixture
def environment(monkeypatch):
    saved = {}
    callbacks = []
    clock = [0.0]
    wall = [200000.0]
    loaded = object()
    events = []

    class Store:
        def __init__(self, _hass, _version, key):
            self.key = key

        async def async_load(self):
            return saved.get(self.key)

        async def async_save(self, data):
            saved[self.key] = data
            events.append("save")

    def interval(_hass, callback, _interval):
        callbacks.append(callback)
        return lambda: callbacks.remove(callback)

    for name, attrs in {
        "homeassistant.config_entries": {"ConfigEntryState": types.SimpleNamespace(LOADED=loaded)},
        "homeassistant.core": {"callback": lambda fn: fn},
        "homeassistant.helpers.event": {"async_track_time_interval": interval},
        "homeassistant.helpers.storage": {"Store": Store},
    }.items():
        mod = types.ModuleType(name)
        mod.__dict__.update(attrs)
        monkeypatch.setitem(sys.modules, name, mod)
    monkeypatch.delitem(sys.modules, PACKAGE + ".recovery_watchdog", raising=False)
    module = importlib.import_module(PACKAGE + ".recovery_watchdog")
    monkeypatch.setattr(module, "time", types.SimpleNamespace(
        monotonic=lambda: clock[0], time=lambda: wall[0]
    ))
    listeners = []

    def listen(fn):
        listeners.append(fn)
        return lambda: listeners.remove(fn)

    client = types.SimpleNamespace(
        recovery_busy=False, recovery_blocked=False, quiescing=False
    )
    client.set_recovery_quiescing = lambda value: setattr(client, "quiescing", value)
    coordinator = types.SimpleNamespace(
        client=client, last_update_success=True,
        recovery_auth_failed=False, recovery_access_denied=False,
        _pending_command=None, async_add_listener=listen,
    )
    entry = types.SimpleNamespace(
        state=loaded, runtime_data=coordinator, options={}, entry_id="test"
    )

    async def reload(entry_id):
        assert entry_id == entry.entry_id
        assert client.quiescing
        assert events[-1] == "save"
        events.append("reload")
        return True

    hass = types.SimpleNamespace(
        is_running=True, config_entries=types.SimpleNamespace(async_reload=reload)
    )
    return types.SimpleNamespace(
        module=module, hass=hass, entry=entry, coordinator=coordinator,
        client=client, clock=clock, wall=wall, events=events, saved=saved,
        callbacks=callbacks, listeners=listeners,
    )


def test_local_watchdog_recovery_and_persisted_budget(environment):
    e = environment

    async def scenario():
        wd = e.module.RecoveryWatchdog(e.hass, e.entry, e.coordinator)
        await wd.async_start()
        e.coordinator.last_update_success = False
        e.listeners[0]()
        e.clock[0] = 3599
        await e.callbacks[0](None)
        assert e.events == []
        e.clock[0] = 3600
        e.client.recovery_blocked = True
        await e.callbacks[0](None)
        assert e.events == []
        e.client.recovery_blocked = False
        await e.callbacks[0](None)
        assert e.events == ["save", "reload"]
        assert not e.client.quiescing
        wd.stop()
        assert e.callbacks == [] and e.listeners == []
        # New instance after config entry reload, same stored attempt history.
        new = e.module.RecoveryWatchdog(e.hass, e.entry, e.coordinator)
        await new.async_start()
        e.clock[0] += 3600
        e.wall[0] += 3600
        await e.callbacks[0](None)
        assert e.events == ["save", "reload"]
        e.clock[0] += 3600
        e.wall[0] += 3600
        await e.callbacks[0](None)
        assert e.events == ["save", "reload", "save", "reload"]
        new.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("guard", ["busy", "auth", "access", "command", "disabled", "shutdown"])
def test_watchdog_skips_unsafe_states(environment, guard):
    e = environment

    async def scenario():
        wd = e.module.RecoveryWatchdog(e.hass, e.entry, e.coordinator)
        await wd.async_start()
        e.coordinator.last_update_success = False
        e.listeners[0]()
        e.clock[0] = 3600
        if guard == "busy":
            e.client.recovery_busy = True
        elif guard == "auth":
            e.coordinator.recovery_auth_failed = True
        elif guard == "access":
            e.coordinator.recovery_access_denied = True
        elif guard == "command":
            e.coordinator._pending_command = ("temperature", 20)
        elif guard == "disabled":
            e.entry.options["auto_recovery"] = False
        elif guard == "shutdown":
            e.hass.is_running = False
        await e.callbacks[0](None)
        assert e.events == []
        wd.stop()

    asyncio.run(scenario())


def test_success_resets_continuous_outage(environment):
    e = environment

    async def scenario():
        wd = e.module.RecoveryWatchdog(e.hass, e.entry, e.coordinator)
        await wd.async_start()
        e.coordinator.last_update_success = False
        e.listeners[0]()
        e.clock[0] = 3500
        e.coordinator.last_update_success = True
        e.listeners[0]()
        e.coordinator.last_update_success = False
        e.listeners[0]()
        e.clock[0] = 3600
        await e.callbacks[0](None)
        assert e.events == []
        e.clock[0] = 7100
        await e.callbacks[0](None)
        assert e.events == ["save", "reload"]
        wd.stop()

    asyncio.run(scenario())


def test_storage_failure_does_not_reload(environment):
    e = environment

    async def scenario():
        wd = e.module.RecoveryWatchdog(e.hass, e.entry, e.coordinator)
        await wd.async_start()
        e.coordinator.last_update_success = False
        e.listeners[0]()
        e.clock[0] = 3600

        async def fail(_data):
            raise OSError("disk unavailable")

        wd._store.async_save = fail
        await e.callbacks[0](None)
        assert e.events == []
        assert not e.client.quiescing
        wd.stop()

    asyncio.run(scenario())
