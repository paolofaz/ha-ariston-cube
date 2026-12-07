"""Async Ariston mobile API client with manually triggered temperature controls.

Uses /api/v2/accounts/login and ar.authToken. Writes are explicit, validated,
single-shot operations with read-before-write and readback; no retry on POST.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
from typing import Any

import aiohttp

from .const import BASE_URL
from .rate_limit import RateLimitActive, RateLimitBackoff
from .model import make_main_request, parse_heating_override, parse_main_data, as_temperature, parse_plants
from .commands import CommandRejected, build_override_request, build_setpoint_request, build_zone_mode_request, build_plant_control_request
from .states import enum_code
from .web_portal import AristonWebPortal, WebPortalError

MOBILE_USER_AGENT = "RestSharp/106.11.7.0"


class AristonError(Exception):
    """Base error (no tokens, passwords or personal identifiers)."""


class AristonAuthError(AristonError):
    """Token invalid or login denied."""


class AristonConnectionError(AristonError):
    """Temporary network/cloud service error."""


class AristonZoneModeNotSent(AristonConnectionError):
    """A temporary failure before the zone-mode write was transmitted."""


class AristonCooldownError(AristonConnectionError):
    """The local rate limiter rejected a request before transmission."""


class AristonResponseError(AristonError):
    """Cloud API response does not match the expected contract."""


def _phase(path: str) -> str:
    """Use non-sensitive request stage names for logs."""
    if path == "/api/v2/accounts/login":
        return "mobile_login"
    if "/plants/lite" in path:
        return "plant_discovery"
    if "/getConsumptionsSettings" in path:
        return "consumption_settings_read"
    if "/features?" in path:
        return "features"
    if "/timeProgs/" in path:
        return "weekly_program"
    if "/dataItems/" in path:
        return "data_write" if "/set?" in path else "data_read"
    if "/zones/" in path and "/deroga?" in path:
        return "heating_override"
    return "cloud_request"


class AristonClient:
    """Async cloud client with serialized reads and bounded explicit writes."""

    def __init__(
        self, session: aiohttp.ClientSession, username: str, password: str,
        *, web_session: aiohttp.ClientSession | None = None,
        rate_limit: RateLimitBackoff | None = None,
    ) -> None:
        self._session = session
        self._username = username
        self._password = password
        self._token: str | None = None
        self._recovery_quiescing = False
        self._features: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()
        self.rate_limit = rate_limit if rate_limit is not None else RateLimitBackoff()
        self.web_portal = AristonWebPortal(
            web_session or session, username, password, rate_limit=self.rate_limit
        )

    @property
    def recovery_busy(self) -> bool:
        """Do not interrupt any read/write transaction or shared HTTP exchange."""
        return (self._lock.locked() or self.web_portal.recovery_busy
                or self.rate_limit._http_lock.locked())

    @property
    def recovery_blocked(self) -> bool:
        """Preserve both the shared HTTP 429 gate and the separate web login pause."""
        return self.rate_limit.remaining_seconds() > 0 or self.web_portal.recovery_blocked

    def set_recovery_quiescing(self, active: bool) -> None:
        """Prevent new cloud operations on the old client during automatic unload."""
        self._recovery_quiescing = active
        self.web_portal.recovery_quiescing = active

    async def _request(
        self, method: str, path: str, *,
        json_body: dict[str, Any] | None = None,
        expect_json: bool = True,
    ) -> Any:
        if self._recovery_quiescing:
            raise AristonConnectionError("Ariston integration recovery in progress")
        stage = _phase(path)
        try:
            self.rate_limit.check()
        except RateLimitActive as exc:
            raise AristonCooldownError(
                f"Ariston HTTP 429 cooldown active at {stage}"
            ) from exc
        headers = {
            "User-Agent": MOBILE_USER_AGENT,
            "ar.authToken": self._token or "",
        }
        try:
            async with self.rate_limit.request(
                self._session.request, method, BASE_URL + path, json=json_body, headers=headers,
                cooldown_error=AristonCooldownError(f"Ariston HTTP 429 cooldown active at {stage}"),
                timeout=aiohttp.ClientTimeout(total=25), allow_redirects=expect_json,
            ) as response:
                if response.status == 401:
                    raise AristonAuthError(f"Ariston HTTP {response.status} at {stage}")
                if response.status == 429:
                    self.rate_limit.record_429(getattr(response, "headers", None), stage=stage)
                    raise AristonConnectionError(f"Ariston HTTP 429 at {stage}")
                if response.status in (403, 405, 408, 425) or response.status >= 500:
                    raise AristonConnectionError(f"Ariston HTTP {response.status} at {stage}")
                if response.status >= 400:
                    raise AristonResponseError(f"Ariston HTTP {response.status} at {stage}")
                if "/account/login" in response.url.path.lower():
                    raise AristonAuthError(f"Redirected to web login at {stage}")
                if not expect_json:
                    if not 200 <= response.status < 300:
                        raise AristonResponseError(f"Unexpected HTTP {response.status} at {stage}")
                    self.rate_limit.record_success()
                    return None
                try:
                    result = await response.json(content_type=None)
                    self.rate_limit.record_success()
                    return result
                except (aiohttp.ContentTypeError, json.JSONDecodeError, ValueError) as exc:
                    raise AristonResponseError(f"Non-JSON cloud reply at {stage}") from exc
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise AristonConnectionError(
                f"Ariston {type(exc).__name__} at {stage}"
            ) from exc

    async def async_login(self) -> None:
        """Request an API token; never expose it in errors or logs."""
        reply = await self._request(
            "POST", "/api/v2/accounts/login",
            json_body={"usr": self._username, "pwd": self._password},
        )
        if not isinstance(reply, dict):
            raise AristonResponseError("Unexpected mobile login reply")
        token = reply.get("token")
        if isinstance(token, str) and token:
            self._token = token
            return
        if reply.get("ok") is False or reply.get("success") is False:
            raise AristonAuthError("Mobile login rejected")
        raise AristonResponseError("Mobile login response without token")

    async def async_list_plants(self) -> list[dict[str, str]]:
        """Fetch gateways using the mobile auth token."""
        if not self._token:
            await self.async_login()
        try:
            return parse_plants(await self._request("GET", "/api/v2/remote/plants/lite"))
        except ValueError as exc:
            raise AristonResponseError("Unexpected plant list response") from exc

    async def _load_features(self, plant_id: str) -> dict[str, Any]:
        if plant_id not in self._features:
            features = await self._request(
                "GET", f"/api/v2/remote/plants/{plant_id}/features?eagerMode=True"
            )
            if not isinstance(features, dict):
                raise AristonResponseError("Unexpected device features")
            self._features[plant_id] = features
        return self._features[plant_id]

    async def async_read_main(self, plant_id: str) -> dict[str, Any]:
        """Read status; refresh expired token at most once."""
        async with self._lock:
            return await self._read_main_locked(plant_id)

    async def _read_main_locked(self, plant_id: str) -> dict[str, Any]:
        if not self._token:
            await self.async_login()
        for attempt in range(2):
            try:
                features = await self._load_features(plant_id)
                result = await self._request(
                    "POST", f"/api/v2/remote/dataItems/{plant_id}/get?umsys=si",
                    json_body=make_main_request(features),
                )
                if not isinstance(result, dict):
                    raise AristonResponseError("Unexpected dataItems reply")
                return result
            except AristonAuthError:
                self._token = None
                self._features.clear()
                if attempt:
                    raise
                await self.async_login()
        raise AristonAuthError("Token refresh failed")

    async def async_set_heating_override(
        self, plant_id: str, temperature: float | None = None, expires_on: datetime | None = None,
        *, replace_active: bool = False,
    ) -> dict[str, dict[str, Any]]:
        """Send one native Deroga change and verify it through the regular read."""
        async with self._lock:
            before = parse_main_data(await self._read_main_locked(plant_id))
            payload = build_override_request(
                before, temperature, expires_on, replace_active=replace_active,
            )
            if payload is None:
                return before
            await self._request(
                "POST", f"/api/v2/remote/zones/{plant_id}/1/deroga?umsys=si",
                json_body=payload, expect_json=False,
            )
            after = parse_main_data(await self._read_main_locked(plant_id))
            state = parse_heating_override(after.get("ZoneDeroga"))
            expected = {"status": "inactive"} if expires_on is None else {
                "status": "active",
                "temperature_c": temperature,
                "expires_on": expires_on.isoformat(),
            }
            if state != expected:
                raise AristonResponseError("Ariston non ha confermato la modifica della deroga")
            return after

    async def async_set_setpoint(
        self, plant_id: str, item_id: str, value: float,
        *, require_manual: bool = False,
    ) -> dict[str, dict[str, Any]]:
        """Single validated write from a fresh reading, followed by verification.

        Unlike ordinary reads, never retry the write POST: a timeout may mean
        the boiler applied it despite the response being lost.
        """
        async with self._lock:
            if not self._token:
                await self.async_login()
            features = await self._load_features(plant_id)
            read_path = f"/api/v2/remote/dataItems/{plant_id}/get?umsys=si"
            fresh_payload = await self._request(
                "POST", read_path, json_body=make_main_request(features),
            )
            fresh = parse_main_data(fresh_payload)
            request = build_setpoint_request(
                fresh, features, item_id, value, require_manual=require_manual
            )
            if request is None:
                return fresh  # unchanged: no POST to the write endpoint

            response = await self._request(
                "POST", f"/api/v2/remote/dataItems/{plant_id}/set?umsys=si",
                json_body=request,
            )
            if isinstance(response, dict) and (
                response.get("success") is False or response.get("ok") is False
            ):
                raise AristonResponseError("Ariston rejected the data write")
            # Readback is a separate read request; it does not resend the command.
            after_payload = await self._request(
                "POST", read_path, json_body=make_main_request(features),
            )
            after = parse_main_data(after_payload)
            actual = as_temperature(after.get(item_id))
            if actual is None or abs(actual - float(value)) > 0.01:
                raise AristonResponseError(
                    "Command submitted but not yet confirmed by cloud; do not repeat immediately"
                )
            return after


    async def async_set_zone_mode(
        self, plant_id: str, mode: int,
    ) -> dict[str, dict[str, Any]]:
        """Select OFF/MANUAL/SCHEDULE without changing the global plant mode."""
        async with self._lock:
            try:
                # Read-only authentication recovery; no zone-mode write has
                # been issued yet. Do not retry the actual set endpoint.
                for attempt in range(2):
                    try:
                        if not self._token:
                            await self.async_login()
                        features = await self._load_features(plant_id)
                        read_path = f"/api/v2/remote/dataItems/{plant_id}/get?umsys=si"
                        fresh = parse_main_data(await self._request(
                            "POST", read_path, json_body=make_main_request(features),
                        ))
                        break
                    except AristonAuthError:
                        self._token = None
                        self._features.clear()
                        if attempt:
                            raise
            except (AristonConnectionError, AristonAuthError) as exc:
                raise AristonZoneModeNotSent("Zone mode write not sent") from exc
            request = build_zone_mode_request(fresh, features, mode)
            if request is None:
                return fresh
            try:
                response = await self._request(
                    "POST", f"/api/v2/remote/dataItems/{plant_id}/set?umsys=si",
                    json_body=request,
                )
            except AristonCooldownError as exc:
                raise AristonZoneModeNotSent("Zone mode write not sent") from exc
            if isinstance(response, dict) and (
                response.get("success") is False or response.get("ok") is False
            ):
                raise AristonResponseError("Ariston refused zone mode")
            after = parse_main_data(await self._request(
                "POST", read_path, json_body=make_main_request(features),
            ))
            if enum_code(after.get("ZoneMode")) != mode:
                raise AristonResponseError(
                    "Mode sent but not yet confirmed; do not retry immediately"
                )
            return after


    async def async_diagnostic_reports(self, plant_id: str) -> dict[str, Any]:
        """On-demand read-only inspection; never log payload or identifiers."""
        paths = {
            "weekly_program": f"/api/v2/remote/timeProgs/{plant_id}/ChZn1?umsys=si",
            "energy_account": f"/api/v2/remote/reports/{plant_id}/energyAccount",
            "consumption_settings": (
                f"/api/v2/remote/plants/{plant_id}/getConsumptionsSettings"
            ),
            "consumption_sequences": (
                f"/api/v2/remote/reports/{plant_id}/consSequencesApi8"
                "?usages=Ch%2CDhw"
            ),
        }
        responses: dict[str, Any] = {}
        async with self._lock:
            if not self._token:
                await self.async_login()
            for kind, path in paths.items():
                try:
                    # Ariston's getConsumptionsSettings is a read-only POST {}.
                    # Do not generalize this exception to control endpoints.
                    if kind == "consumption_settings":
                        responses[kind] = await self._request(
                            "POST", path, json_body={}
                        )
                    else:
                        responses[kind] = await self._request("GET", path)
                except AristonError as exc:
                    responses[kind] = exc
        return responses


    async def async_set_plant_control(self, plant_id: str, item_id: str, value: int):
        """One explicit global control write and a separate verification read."""
        async with self._lock:
            if not self._token:
                await self.async_login()
            features = await self._load_features(plant_id)
            read_path = f"/api/v2/remote/dataItems/{plant_id}/get?umsys=si"
            fresh = parse_main_data(await self._request(
                "POST", read_path, json_body=make_main_request(features)))
            body = build_plant_control_request(fresh, features, item_id, value)
            if body is None:
                return fresh
            response = await self._request(
                "POST", f"/api/v2/remote/dataItems/{plant_id}/set?umsys=si",
                json_body=body)
            if isinstance(response, dict) and (
                response.get("success") is False or response.get("ok") is False
            ):
                raise AristonResponseError("Ariston refused plant control")
            after = parse_main_data(await self._request(
                "POST", read_path, json_body=make_main_request(features)))
            if enum_code(after.get(item_id)) != value:
                raise AristonResponseError(
                    "Plant command sent but unconfirmed: do not retry immediately")
            return after



    async def async_probe_dhw_comfort_menu(self, plant_id: str) -> Any:
        """Probe the authentic R2 session, not a mobile token on a web route."""
        try:
            data = await self.web_portal.async_read_comfort(plant_id)
            return [{"id": "U6_9_2", "value": data["value"]}]
        except WebPortalError as exc:
            return exc

    async def async_probe_weekly_methods(self, plant_id: str) -> dict[str, Any]:
        """Read-only HTTP OPTIONS probe on the already-known Cube S GET route.

        OPTIONS sends no schedule payload. An Allow header may indicate
        supported methods, but does not establish their request schemas.
        """
        async with self._lock:
            if not self._token:
                await self.async_login()
            path = f"/api/v2/remote/timeProgs/{plant_id}/ChZn1?umsys=si"
            headers = {
                "User-Agent": MOBILE_USER_AGENT,
                "ar.authToken": self._token or "",
            }
            try:
                try:
                    self.rate_limit.check()
                except RateLimitActive as exc:
                    raise AristonConnectionError(
                        "Ariston HTTP 429 cooldown active at cloud_probe"
                    ) from exc
                async with self.rate_limit.request(
                    self._session.request, "OPTIONS", BASE_URL + path, headers=headers,
                    cooldown_error=AristonCooldownError("Ariston HTTP 429 cooldown active at cloud_probe"),
                    timeout=aiohttp.ClientTimeout(total=25),
                    allow_redirects=False,
                ) as response:
                    if response.status == 429:
                        self.rate_limit.record_429(
                            getattr(response, "headers", None), stage="cloud_probe"
                        )
                        raise AristonConnectionError("Ariston HTTP 429 at cloud_probe")
                    if response.status < 400:
                        self.rate_limit.record_success()
                    allow = response.headers.get("Allow", "")
                    cors = response.headers.get("Access-Control-Allow-Methods", "")
                    # Only ordinary verb names; do not expose any other
                    # headers, server error pages, cookies or URLs.
                    recognized = {"GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"}
                    verbs = sorted({
                        word.strip().upper()
                        for word in (allow + "," + cors).split(",")
                        if word.strip().upper() in recognized
                    })
                    return {
                        "http_status": response.status,
                        "declared_methods": verbs,
                        "conclusive": False,
                        "note": (
                            "HTTP OPTIONS only. A declared POST/PUT method does not "
                            "prove the correct weekly-program write payload."
                        ),
                    }
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                raise AristonConnectionError(
                    "HTTP OPTIONS weekly programme probe unavailable"
                ) from exc


    async def async_test_write_weekly_slice(
        self, plant_id: str, day: int, from_time: str, to_time: str,
        expected_fingerprint: str,
    ) -> dict[str, Any]:
        """One experimental, user-confirmed POST followed by one GET.

        Server OPTIONS advertises POST on the GET endpoint; the JSON shape
        remains a hypothesis. A failed/ambiguous reply is NEVER retried.
        """
        from .weekly_write import build_test_write, confirm_weekly_write

        async with self._lock:
            if not self._token:
                await self.async_login()
            path = f"/api/v2/remote/timeProgs/{plant_id}/ChZn1?umsys=si"
            # A new source read, not the cached schedule coordinator state.
            try:
                before = await self._request("GET", path)
            except AristonAuthError:
                self._token = None
                self._features.clear()
                await self.async_login()
                before = await self._request("GET", path)
            if not isinstance(before, dict):
                raise AristonResponseError("Invalid Cube S weekly schedule response")
            try:
                body, expected, preview = build_test_write(
                    before, day, from_time, to_time, expected_fingerprint
                )
            except ValueError as exc:
                raise CommandRejected(str(exc)) from exc

            # Exactly ONE POST. Do not try a different JSON wrapper, route
            # or HTTP method if Ariston rejects the request.
            reply = await self._request("POST", path, json_body=body)
            if isinstance(reply, dict) and (
                reply.get("success") is False or reply.get("ok") is False
            ):
                raise AristonResponseError(
                    "Cloud rejected the experimental schedule write; do not retry"
                )
            # Exact weekday comparison; no retry after ambiguous write.
            after = await self._request("GET", path)
            if not confirm_weekly_write(after, expected):
                raise AristonResponseError(
                    "POST attempted; Cube S schedule NOT CONFIRMED. "
                    "Check the official app before attempting anything else"
                )
            return {
                "status": "confirmed_by_fresh_cloud_read",
                "weekday": preview["weekday"],
                "before": preview["before"],
                "after": preview["after"],
                "changed": True,
            }


    async def async_write_weekly_change(
        self, plant_id: str, day: int, operation: str,
        *, from_time: str = "", to_time: str = "",
        end_time: str = "", preset: str = "",
        expected_fingerprint: str,
    ) -> dict[str, Any]:
        """Apply exactly ONE user-approved schedule change; never retry POST.

        Supports moving a boundary, adding Comfort/Economy, or removing a
        boundary. Full seven-day validation, fresh fingerprint, one POST,
        one readback. The UI must always request an explicit confirmation.
        """
        from .weekly_changes import build_weekly_change, confirm_weekly_write

        async with self._lock:
            if not self._token:
                await self.async_login()
            path = f"/api/v2/remote/timeProgs/{plant_id}/ChZn1?umsys=si"
            try:
                before = await self._request("GET", path)
            except AristonAuthError:
                # Read-only authentication recovery. Never repeat the POST.
                self._token = None
                self._features.clear()
                await self.async_login()
                before = await self._request("GET", path)
            if not isinstance(before, dict):
                raise AristonResponseError("Invalid Cube S weekly response")
            try:
                body, expected, preview = build_weekly_change(
                    before, day, operation, from_time=from_time,
                    to_time=to_time, end_time=end_time, preset=preset,
                    expected_fingerprint=expected_fingerprint,
                )
            except ValueError as exc:
                raise CommandRejected(str(exc)) from exc

            # This is the only schedule POST. If it fails or times out,
            # NEVER retry automatically: the boiler may have accepted it.
            reply = await self._request("POST", path, json_body=body)
            if isinstance(reply, dict) and (
                reply.get("success") is False or reply.get("ok") is False
            ):
                raise AristonResponseError(
                    "Cube S rejected the change; no automatic retry"
                )
            after = await self._request("GET", path)
            if not confirm_weekly_write(after, expected):
                raise AristonResponseError(
                    "POST attempted but weekly schedule NOT CONFIRMED. "
                    "Check the official Ariston app before any other change"
                )
            return {
                "status": "confirmed_by_fresh_cloud_read",
                "weekday": preview["weekday"],
                "operation": operation,
                "before": preview["before"],
                "after": preview["after"],
                "changed": True,
            }


    async def async_clone_weekly_days(
        self, plant_id: str, source_day: int, destinations: list[int],
        expected_fingerprint: str,
    ) -> dict[str, Any]:
        """One user-confirmed cloud POST cloning one day onto multiple days.

        The Ariston mobile schedule POST is not retried on timeout, failure,
        or ambiguous GET verification. We require a fresh source fingerprint
        before POST and exact full-week match after exactly one POST.
        """
        from .weekly_clone import (
            build_clone_weekly_days, confirm_weekly_write,
        )

        async with self._lock:
            if not self._token:
                await self.async_login()
            path = f"/api/v2/remote/timeProgs/{plant_id}/ChZn1?umsys=si"
            try:
                before = await self._request("GET", path)
            except AristonAuthError:
                # Retry GET authorization only, never a schedule write.
                self._token = None
                self._features.clear()
                await self.async_login()
                before = await self._request("GET", path)
            if not isinstance(before, dict):
                raise AristonResponseError("Invalid Cube S weekly response")
            try:
                body, expected, proposal = build_clone_weekly_days(
                    before, source_day, destinations, expected_fingerprint
                )
            except ValueError as exc:
                raise CommandRejected(str(exc)) from exc
            # One POST covers every destination; no one-POST-per-day loop.
            response = await self._request("POST", path, json_body=body)
            if isinstance(response, dict) and (
                response.get("success") is False or response.get("ok") is False
            ):
                raise AristonResponseError(
                    "Cube S rejected day cloning; no automatic retry"
                )
            after = await self._request("GET", path)
            if not confirm_weekly_write(after, expected):
                raise AristonResponseError(
                    "Clone POST sent but not confirmed for the entire week. "
                    "Inspect the official Ariston app before any retry"
                )
            return {
                "status": "confirmed_by_fresh_cloud_read",
                "operation": "clone",
                "source_weekday": proposal["source_weekday"],
                "destination_weekdays": proposal["destination_weekdays"],
                "changed_weekdays": proposal["changed_weekdays"],
                "changed": True,
            }


    async def async_read_weekly_program(self, plant_id: str) -> dict[str, Any]:
        """Read the existing Cube S schedule. Never issue a programme write."""
        async with self._lock:
            if not self._token:
                await self.async_login()
            path = f"/api/v2/remote/timeProgs/{plant_id}/ChZn1?umsys=si"
            for attempt in range(2):
                try:
                    result = await self._request("GET", path)
                    if not isinstance(result, dict):
                        raise AristonResponseError("Unsupported weekly programme response")
                    return result
                except AristonAuthError:
                    self._token = None
                    self._features.clear()
                    if attempt:
                        raise
                    await self.async_login()
            raise AristonAuthError("Weekly programme authentication failed")



    async def async_read_energy_account(self, plant_id: str) -> dict[str, Any]:
        """Read last-month gas totals; never request a write endpoint."""
        async with self._lock:
            if not self._token:
                await self.async_login()
            path = f"/api/v2/remote/reports/{plant_id}/energyAccount"
            for attempt in range(2):
                try:
                    result = await self._request("GET", path)
                    if not isinstance(result, dict):
                        raise AristonResponseError("Invalid energy account response")
                    return result
                except AristonAuthError:
                    self._token = None
                    self._features.clear()
                    if attempt:
                        raise
                    await self.async_login()
            raise AristonAuthError("Energy report authorization failed")



    async def async_read_gas_sequences(self, plant_id: str) -> list[dict[str, Any]]:
        """Fetch two-hour heating/DHW consumption via the existing reports API."""
        async with self._lock:
            if not self._token:
                await self.async_login()
            path = (
                f"/api/v2/remote/reports/{plant_id}/consSequencesApi8"
                "?usages=Ch%2CDhw&hasSlp=False"
            )
            for attempt in range(2):
                try:
                    result = await self._request("GET", path)
                    if not isinstance(result, list):
                        raise AristonResponseError("Unexpected consumption-series response")
                    return result
                except AristonAuthError:
                    self._token = None
                    self._features.clear()
                    if attempt:
                        raise
                    await self.async_login()
            raise AristonAuthError("Consumption report authentication failed")
