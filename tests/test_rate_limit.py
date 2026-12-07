"""Offline contract tests for the shared mobile / web Ariston HTTP 429 backoff."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
import importlib
from pathlib import Path
import sys
import types

import pytest
from yarl import URL


ROOT = Path(__file__).resolve().parents[1] / "custom_components/ariston_cube"
PACKAGE = "_ariston_cube_testpkg"
if PACKAGE not in sys.modules:
    pkg = types.ModuleType(PACKAGE)
    pkg.__path__ = [str(ROOT)]
    sys.modules[PACKAGE] = pkg

limiting = importlib.import_module(PACKAGE + ".rate_limit")
api = importlib.import_module(PACKAGE + ".api")
web = importlib.import_module(PACKAGE + ".web_portal")


class Reply:
    def __init__(self, value=None, *, status=200, headers=None, path="/R2/Account/Login"):
        self.value = value
        self.status = status
        self.headers = headers or {}
        self.url = URL(api.BASE_URL + path)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None

    async def json(self, **_kwargs):
        return self.value

    async def text(self):
        return self.value


class CookieJar:
    def update_cookies(self, *_args, **_kwargs):
        pass


class Session:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []
        self.cookie_jar = CookieJar()

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return self.replies.pop(0)

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def post(self, url, **kwargs):
        return self.request("POST", url, **kwargs)


def test_backoff_15_30_60_and_cap():
    t = [100.0]
    limit = limiting.RateLimitBackoff(clock=lambda: t[0])
    for expected in (900, 1800, 3600, 3600, 3600, 3600):
        limit.record_429()
        assert limit.remaining_seconds() == expected
        with pytest.raises(limiting.RateLimitActive):
            limit.check()
        t[0] += expected
        limit.check()  # Cooldown expired; an ordinary scheduled poll may try.
    # Repeated 429 responses escalate until a successful response occurs.
    limit.record_success()
    limit.record_429()
    assert limit.remaining_seconds() == 900


def test_retry_after_delay_and_date_are_respected():
    t = [100.0]
    limit = limiting.RateLimitBackoff(clock=lambda: t[0])
    limit.record_429({"Retry-After": "1800"})
    assert limit.remaining_seconds() == 1800
    t[0] += 1800
    date = format_datetime(datetime.now(timezone.utc) + timedelta(hours=2), usegmt=True)
    limit.record_429({"retry-after": date})
    assert 7190 < limit.remaining_seconds() <= 7201


def test_invalid_retry_after_uses_local_policy():
    limit = limiting.RateLimitBackoff(clock=lambda: 0.0)
    limit.record_429({"Retry-After": "invalid-date"})
    assert limit.remaining_seconds() == 900


def test_success_in_flight_cannot_cancel_active_cooldown():
    t = [0.0]
    limit = limiting.RateLimitBackoff(clock=lambda: t[0])
    limit.record_429()
    limit.record_success()
    assert limit.remaining_seconds() == 900
    t[0] = 900.0
    limit.record_429()
    assert limit.remaining_seconds() == 1800


def test_mobile_429_blocks_mobile_and_web_without_new_network_requests():
    mobile = Session(
        Reply(status=429, headers={"Retry-After": "600"}, path="/api/v2/accounts/login"),
        Reply({"token": "ok"}, path="/api/v2/accounts/login"),
    )
    web_session = Session()
    client = api.AristonClient(mobile, "u", "p", web_session=web_session)
    t = [10.0]
    client.rate_limit._clock = lambda: t[0]
    with pytest.raises(api.AristonConnectionError, match="429 at mobile_login"):
        asyncio.run(client.async_login())
    assert len(mobile.calls) == 1
    assert client.rate_limit.remaining_seconds() == 900
    with pytest.raises(api.AristonConnectionError, match="429 cooldown"):
        asyncio.run(client.async_login())
    with pytest.raises(web.WebPortalAuthError, match="429"):
        asyncio.run(client.web_portal.async_read_comfort("GW123"))
    assert len(mobile.calls) == 1
    assert len(web_session.calls) == 0
    t[0] += 900
    asyncio.run(client.async_login())
    assert client.rate_limit.remaining_seconds() == 0
    assert len(mobile.calls) == 2


def test_web_login_429_blocks_mobile_login_as_well():
    mobile = Session()
    web_session = Session(Reply("limit", status=429))
    client = api.AristonClient(mobile, "u", "p", web_session=web_session)
    with pytest.raises(web.WebPortalAuthError, match="429"):
        asyncio.run(client.web_portal.async_read_metering("GW123"))
    with pytest.raises(api.AristonConnectionError, match="429 cooldown"):
        asyncio.run(client.async_login())
    assert len(web_session.calls) == 1
    assert mobile.calls == []


def test_web_data_429_blocks_mobile_and_additional_web_requests(caplog):
    mobile = Session()
    web_session = Session(Reply(status=429, headers={"Retry-After": "900"}))
    client = api.AristonClient(mobile, "u", "p", web_session=web_session)
    client.rate_limit._clock = lambda: 10.0
    client.web_portal._logged_in = True
    with pytest.raises(web.WebPortalError, match="HTTP 429"):
        asyncio.run(client.web_portal.async_read_comfort("GW123"))
    assert client.rate_limit.remaining_seconds() > 800
    with pytest.raises(web.WebPortalAuthError, match="HTTP 429"):
        asyncio.run(client.web_portal.async_read_comfort("GW123"))
    with pytest.raises(api.AristonConnectionError, match="429 cooldown"):
        asyncio.run(client.async_login())
    assert len(web_session.calls) == 1
    assert mobile.calls == []
    assert caplog.messages == [
        "Ariston returned HTTP 429 at web_comfort. Cloud requests paused for 900 seconds"
    ]


def test_r2_login_post_429_triggers_shared_cooldown():
    form = '<input type="hidden" name="__RequestVerificationToken" value="abc">'
    web_session = Session(Reply(form), Reply(status=429))
    mobile = Session()
    client = api.AristonClient(mobile, "u", "p", web_session=web_session)
    with pytest.raises(web.WebPortalAuthError, match="POST HTTP 429"):
        asyncio.run(client.web_portal.async_read_comfort("GW123"))
    assert len(web_session.calls) == 2
    with pytest.raises(api.AristonConnectionError, match="429 cooldown"):
        asyncio.run(client.async_login())
    assert mobile.calls == []


def test_429_on_command_post_is_not_retried_or_queued():
    session = Session(Reply(status=429, path="/api/v2/remote/dataItems/GW123/set"))
    client = api.AristonClient(session, "u", "p")
    client._token = "TEST_TOKEN"
    async def write_once():
        await client._request(
            "POST", "/api/v2/remote/dataItems/GW123/set?umsys=si",
            json_body={"items": []},
        )
    with pytest.raises(api.AristonConnectionError, match="HTTP 429"):
        asyncio.run(write_once())
    with pytest.raises(api.AristonConnectionError, match="429 cooldown"):
        asyncio.run(write_once())
    assert [method for method, *_ in session.calls] == ["POST"]


def test_other_temporary_errors_do_not_trigger_429_backoff():
    session = Session(
        Reply(status=503, path="/api/v2/accounts/login"),
        Reply({"token": "ok"}, path="/api/v2/accounts/login"),
    )
    client = api.AristonClient(session, "u", "p")
    with pytest.raises(api.AristonConnectionError, match="503"):
        asyncio.run(client.async_login())
    assert client.rate_limit.remaining_seconds() == 0
    asyncio.run(client.async_login())
    assert len(session.calls) == 2



def test_persistent_cooldown_survives_new_monotonic_clock():
    gate = limiting.RateLimitBackoff(clock=lambda: 50, wall_clock=lambda: 1000)
    gate.record_429({"Retry-After": "1800"})
    restored = limiting.RateLimitBackoff(clock=lambda: 2, wall_clock=lambda: 1300)
    restored.restore(gate.snapshot())
    assert restored.remaining_seconds() == 1500
    with pytest.raises(limiting.RateLimitActive):
        restored.check()


def test_shared_http_gate_rechecks_cooldown_before_queued_request():
    async def scenario():
        saved = []
        async def save(data):
            saved.append(data)
        gate = limiting.RateLimitBackoff(save=save)
        entered = asyncio.Event()
        release = asyncio.Event()
        calls = []

        async def first():
            async with gate.request(lambda: Reply(status=429), cooldown_error=RuntimeError("cooldown")):
                entered.set()
                await release.wait()
                gate.record_429()

        async def second():
            await entered.wait()
            def factory():
                calls.append("sent")
                return Reply()
            with pytest.raises(RuntimeError, match="cooldown"):
                async with gate.request(factory, cooldown_error=RuntimeError("cooldown")):
                    pass

        a = asyncio.create_task(first())
        b = asyncio.create_task(second())
        await entered.wait()
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(a, b)
        assert calls == []
        assert gate.request_count == 1
        assert saved and saved[-1]["strikes"] == 1
    asyncio.run(scenario())


def test_recovery_guards_keep_existing_cooldowns_and_prevent_old_client_requests():
    mobile = Session()
    web_session = Session()
    client = api.AristonClient(mobile, "u", "p", web_session=web_session)
    assert not client.recovery_busy
    assert not client.recovery_blocked
    client.rate_limit.record_429()
    assert client.recovery_blocked
    client.rate_limit._blocked_until = 0
    client.web_portal._web_login_blocked_until = web.time.monotonic() + 7200
    assert client.recovery_blocked
    client.web_portal._web_login_blocked_until = 0
    assert not client.recovery_blocked

    async def verify():
        async with client._lock:
            assert client.recovery_busy
        async with client.web_portal._lock:
            assert client.recovery_busy
        client.set_recovery_quiescing(True)
        with pytest.raises(api.AristonConnectionError, match="recovery"):
            await client.async_login()
        with pytest.raises(web.WebPortalAuthError, match="recovery"):
            await client.web_portal.async_read_comfort("GW123")
        assert not mobile.calls and not web_session.calls
        client.set_recovery_quiescing(False)

    asyncio.run(verify())
