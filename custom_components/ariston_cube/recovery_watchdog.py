"""Conservative, local-only recovery of a long-unavailable main coordinator."""

from __future__ import annotations

from datetime import timedelta
import logging
import time

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store

from .const import CONF_AUTO_RECOVERY
from .recovery_policy import may_reload, recent_attempts

_LOGGER = logging.getLogger(__name__)
CHECK_INTERVAL = timedelta(minutes=1)


class RecoveryWatchdog:
    """Observe normal polling; never issue a probe or retry a cloud command."""

    def __init__(self, hass, entry, coordinator):
        self.hass = hass
        self.entry = entry
        self.coordinator = coordinator
        self._store = Store(hass, 1, f"ariston_cube.recovery.{entry.entry_id}")
        self._attempts: list[float] = []
        self._offline_since: float | None = None
        self._stopped = False
        self._running = False
        self._unsubscribers = []

    async def async_start(self) -> None:
        """Restore the budget before installing local observation callbacks."""
        try:
            stored = await self._store.async_load()
            if stored is not None:
                if not isinstance(stored, dict) or not isinstance(stored.get("attempts"), list):
                    raise ValueError("Invalid watchdog history")
                self._attempts = recent_attempts(stored["attempts"], time.time())
        except Exception as exc:
            _LOGGER.warning("Ariston Cube watchdog disabled: cannot restore reload history (%s)", type(exc).__name__)
            return
        self._unsubscribers.append(self.coordinator.async_add_listener(self._observe))
        self._unsubscribers.append(async_track_time_interval(
            self.hass, self._async_tick, CHECK_INTERVAL
        ))
        self._observe()

    @callback
    def stop(self) -> None:
        """Stop observation, without cancelling a reload already in progress."""
        self._stopped = True
        for unsubscribe in self._unsubscribers:
            unsubscribe()
        self._unsubscribers.clear()

    @callback
    def _observe(self) -> None:
        if self._stopped or not self.entry.options.get(CONF_AUTO_RECOVERY, True):
            self._offline_since = None
        elif self.coordinator.last_update_success:
            self._offline_since = None
        elif self._offline_since is None:
            self._offline_since = time.monotonic()

    def _eligible(self) -> bool:
        coordinator = self.coordinator
        client = coordinator.client
        aligner = getattr(coordinator, "energy_hour_aligner", None)
        return (
            not self._stopped
            and self.hass.is_running
            and self.entry.state is ConfigEntryState.LOADED
            and self.entry.runtime_data is coordinator
            and self.entry.options.get(CONF_AUTO_RECOVERY, True)
            and not coordinator.last_update_success
            and not coordinator.recovery_auth_failed
            and not coordinator.recovery_access_denied
            and coordinator._pending_command is None
            and not client.recovery_busy
            and not client.recovery_blocked
            and (aligner is None or not aligner._lock.locked())
        )

    async def _async_tick(self, _now) -> None:
        self._observe()
        if self._running or not self._eligible():
            return
        now = time.time()
        if not may_reload(self._offline_since, time.monotonic(), self._attempts, now):
            return
        self._running = True
        client = self.coordinator.client
        reserved = False
        try:
            # Persist BEFORE any reload; a failed reload still consumes budget.
            self._attempts = recent_attempts(self._attempts, now) + [now]
            await self._store.async_save({"attempts": self._attempts})
            # A poll, new command, option change or cooldown may have occurred
            # while storage yielded. Never reload if any guard is now false.
            if not self._eligible():
                return
            client.set_recovery_quiescing(True)
            reserved = True
            _LOGGER.warning(
                "Ariston Cube watchdog: main data unavailable for at least 60 minutes; reloading config entry"
            )
            result = await self.hass.config_entries.async_reload(self.entry.entry_id)
            if result:
                _LOGGER.info("Ariston Cube watchdog: config entry reloaded successfully")
            else:
                _LOGGER.warning("Ariston Cube watchdog: reload did not complete successfully; normal HA recovery applies")
        except Exception as exc:
            _LOGGER.warning("Ariston Cube watchdog: recovery attempt failed (%s)", type(exc).__name__)
        finally:
            if reserved and not self._stopped:
                client.set_recovery_quiescing(False)
            self._running = False
