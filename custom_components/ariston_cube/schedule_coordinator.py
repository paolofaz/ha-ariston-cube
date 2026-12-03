"""Infrequent independent cloud polling for the Cube S weekly programme."""

from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
from typing import Any

from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import AristonConnectionError, AristonError
from .weekly_program import parse_weekly_program

_LOGGER = logging.getLogger(__name__)

SCHEDULE_REFRESH_INTERVAL = timedelta(hours=3)
INITIAL_READ_DELAY_SECONDS = 60
INITIAL_RETRY_SECONDS = 300
SCHEDULE_RECOVERY_SECONDS = 900


class AristonWeeklyCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Optional schedule coordinator: failures do not block boiler controls."""

    def __init__(self, hass, main_coordinator) -> None:
        super().__init__(
            hass, _LOGGER, name="ariston_cube_weekly_program",
            update_interval=SCHEDULE_REFRESH_INTERVAL,
        )
        self.client = main_coordinator.client
        self.plant_id = main_coordinator.plant_id
        self.plant_name = main_coordinator.plant_name

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            result = await self.client.async_read_weekly_program(self.plant_id)
            return parse_weekly_program(result)
        except (AristonError, ValueError) as exc:
            remaining = self.client.rate_limit.remaining_seconds()
            retry_after = None
            if remaining > 0:
                # HA schedules from the current whole second. Round past the cooldown.
                retry_after = remaining + 1
            elif self.data is None and self.last_update_success:
                # The initial background read has no schedule to display yet.
                retry_after = INITIAL_RETRY_SECONDS
            elif isinstance(exc, AristonConnectionError):
                retry_after = SCHEDULE_RECOVERY_SECONDS
            raise UpdateFailed(
                f"Unable to read Cube S weekly programme: {exc}", retry_after=retry_after
            ) from exc



def get_or_create_weekly_coordinator(hass, entry) -> AristonWeeklyCoordinator:
    """Share precisely one schedule poller across sensor and calendar platforms."""
    main = entry.runtime_data
    current = getattr(main, "weekly_coordinator", None)
    if current is not None:
        return current
    current = AristonWeeklyCoordinator(hass, main)
    main.weekly_coordinator = current
    async def initial_read():
        await asyncio.sleep(INITIAL_READ_DELAY_SECONDS)
        await current.async_refresh()

    entry.async_create_background_task(
        hass, initial_read(), "Ariston Cube weekly programme initial read"
    )
    return current
