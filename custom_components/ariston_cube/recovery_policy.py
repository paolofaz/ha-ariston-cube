"""Local-only watchdog timing policy (no Home Assistant or cloud I/O)."""

from __future__ import annotations

import math

OFFLINE_SECONDS = 3600
MIN_RELOAD_SECONDS = 7200
WINDOW_SECONDS = 86400
MAX_RELOADS = 3


def recent_attempts(values, now: float) -> list[float]:
    """Retain a rolling 24-hour history; future timestamps fail closed."""
    return sorted(
        float(value) for value in values
        if type(value) in (float, int)
        and math.isfinite(value)
        and now - value < WINDOW_SECONDS
    )


def may_reload(
    offline_since: float | None,
    monotonic_now: float,
    attempts: list[float],
    wall_now: float,
) -> bool:
    """Check outage duration and both independent reload limits."""
    if offline_since is None or monotonic_now - offline_since < OFFLINE_SECONDS:
        return False
    recent = recent_attempts(attempts, wall_now)
    return len(recent) < MAX_RELOADS and (
        not recent or wall_now - recent[-1] >= MIN_RELOAD_SECONDS
    )
