"""One persistent request gate per Home Assistant instance."""
from __future__ import annotations

import asyncio

from homeassistant.helpers.storage import Store

from .rate_limit import RateLimitBackoff

_STORAGE_KEY = "ariston_cube.cloud_cooldown"
_RUNTIME_KEY = "ariston_cube_shared_rate_limit"


async def async_get_shared_rate_limit(hass) -> RateLimitBackoff:
    """Keep the same gate on entry reload, setup retry and config flow."""
    state = hass.data.setdefault(_RUNTIME_KEY, {"lock": asyncio.Lock()})
    async with state["lock"]:
        if "gate" not in state:
            store = Store(hass, 1, _STORAGE_KEY)
            gate = RateLimitBackoff(min_interval=1.0, save=store.async_save)
            gate.restore(await store.async_load())
            state["gate"] = gate
        return state["gate"]
