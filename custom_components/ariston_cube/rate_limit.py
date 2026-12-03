"""Shared, conservative HTTP 429 cooldown for the Ariston NET cloud.

The mobile API and cookie-authenticated R2 portal share one instance per
Home Assistant instance. Nothing here retries or queues cloud writes.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import logging
import math
import time

_LOGGER = logging.getLogger(__name__)


class RateLimitActive(Exception):
    """Cloud requests are suspended locally after an HTTP 429."""


def _retry_after_seconds(headers: Mapping[str, str] | None) -> float:
    """Accept an RFC Retry-After delay or HTTP date without storing headers."""
    if not headers:
        return 0.0
    raw = headers.get("Retry-After") or headers.get("retry-after")
    if raw is None:
        return 0.0
    value = str(raw).strip()
    if value.isdecimal():
        # Avoid absurdly long / malformed numeric values.
        return float(value) if len(value) < 12 else 0.0
    try:
        deadline = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    return max(0.0, (deadline - datetime.now(timezone.utc)).total_seconds())


class RateLimitBackoff:
    """Fail fast during cooldown; never sleep in, queue, or retry an API call.

    After repeated HTTP 429 responses: 15, 30, then 60 minutes
    (capped). A valid Retry-After may demand a longer pause.
    A subsequent successful response resets the escalation only when the
    existing cooldown has expired. An in-flight success cannot clear a 429.
    """

    def __init__(
        self, *, clock: Callable[[], float] | None = None,
        wall_clock: Callable[[], float] | None = None,
        min_interval: float = 0.0, save=None,
    ) -> None:
        self._clock = clock or time.monotonic
        self._wall_clock = wall_clock or time.time
        self._blocked_until = 0.0
        self._strikes = 0
        self._http_lock = asyncio.Lock()
        self._min_interval = min_interval
        self._last_request = None
        self._save = save
        self._dirty = False
        self.request_count = 0

    def snapshot(self) -> dict:
        """Store only cooldown metadata, not credentials or plant details."""
        return {
            "blocked_until": self._wall_clock() + self.remaining_seconds(),
            "strikes": self._strikes,
        }

    def restore(self, data) -> None:
        """Convert the stored UTC deadline to this process's monotonic clock."""
        if not isinstance(data, dict):
            return
        deadline = data.get("blocked_until")
        strikes = data.get("strikes")
        if (
            type(deadline) not in (int, float) or not math.isfinite(deadline)
            or type(strikes) is not int or not 0 <= strikes <= 5
        ):
            return
        self._strikes = strikes
        self._blocked_until = self._clock() + max(0.0, deadline - self._wall_clock())

    async def _persist(self) -> None:
        if self._save is not None and self._dirty:
            try:
                await self._save(self.snapshot())
            except Exception:
                _LOGGER.warning("Could not persist Ariston cooldown; in-memory protection remains active")
            else:
                self._dirty = False

    @asynccontextmanager
    async def request(self, factory, *args, cooldown_error, **kwargs):
        """Serialize every HTTP exchange, including both web login steps."""
        def check():
            try:
                self.check()
            except RateLimitActive as exc:
                raise cooldown_error from exc

        check()  # Never queue an operation that is already blocked.
        async with self._http_lock:
            check()
            if self._last_request is not None and self._min_interval:
                delay = self._min_interval - (self._clock() - self._last_request)
                if delay > 0:
                    await asyncio.sleep(delay)
            check()
            self._last_request = self._clock()
            self.request_count += 1
            try:
                async with factory(*args, **kwargs) as response:
                    yield response
            finally:
                await self._persist()


    def remaining_seconds(self) -> float:
        return max(0.0, self._blocked_until - self._clock())

    def check(self) -> None:
        if self.remaining_seconds() > 0:
            raise RateLimitActive("Ariston HTTP 429 cooldown active")

    def record_429(
        self, headers: Mapping[str, str] | None = None, *, stage: str = "cloud request"
    ) -> None:
        self._strikes = min(self._strikes + 1, 5)
        delay = min(900 * (2 ** (self._strikes - 1)), 3600)
        delay = max(delay, _retry_after_seconds(headers))
        self._blocked_until = max(self._blocked_until, self._clock() + delay)
        self._dirty = True
        _LOGGER.warning(
            "Ariston returned HTTP 429 at %s. Cloud requests paused for %.0f seconds",
            stage, self.remaining_seconds(),
        )

    def record_success(self) -> None:
        if self.remaining_seconds() <= 0 and self._strikes:
            self._blocked_until = 0.0
            self._strikes = 0
            self._dirty = True
