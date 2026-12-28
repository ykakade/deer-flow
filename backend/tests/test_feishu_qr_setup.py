"""Feishu scan-to-create sessions are paced, owner-scoped and never expose the secret."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from app.channels import feishu_qr_setup
from app.channels.feishu_qr_setup import FeishuAppRegistration, FeishuQRSetup, FeishuSetupOutcome
from app.channels.wechat_qr_login import QRLoginError

INIT = {"supported_auth_methods": ["client_secret"]}
BEGIN = {
    "device_code": "private-device-code",
    "verification_uri_complete": "https://open.feishu.cn/page/launcher?user_code=AB-CD",
    "expires_in": 3600,
    "interval": 5,
}
PENDING = (400, {"error": "authorization_pending"})
CONFIRMED = {"client_id": "cli_new", "client_secret": "top-secret", "user_info": {"open_id": "ou_scanner", "tenant_brand": "feishu"}}


class Clock:
    now = 1000.0

    def monotonic(self) -> float:
        return self.now


class Registration:
    """Feishu's registration endpoint below the real HTTP client."""

    def __init__(self) -> None:
        self.replies: list = [INIT, BEGIN]
        self.requests: list[tuple[str, dict[str, str]]] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        form = {key: value[0] for key, value in parse_qs(request.content.decode()).items()}
        self.requests.append((str(request.url), form))
        reply = self.replies.pop(0)
        if callable(reply):
            reply = await reply()
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, bytes):
            return httpx.Response(200, content=reply)
        status, body = reply if isinstance(reply, tuple) else (200, reply)
        return httpx.Response(status, json=body)


@pytest.fixture
def clock(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(feishu_qr_setup, "time", clock)
    return clock


@pytest.fixture
def remote(monkeypatch, clock):
    remote = Registration()
    client = httpx.AsyncClient
    monkeypatch.setattr(feishu_qr_setup.httpx, "AsyncClient", lambda **options: client(transport=httpx.MockTransport(remote), **options))
    return remote


@pytest.fixture
def apply():
    return AsyncMock(return_value=FeishuSetupOutcome({"provider": "feishu"}, "connected"))


async def _poll(setup, session, apply, clock, *replies, remote):
    remote.replies.extend(replies)
    clock.now += session["poll_interval"]
    return await setup.poll("alice", session["id"], apply)


@pytest.mark.asyncio
async def test_scan_applies_the_registered_app_once_without_exposing_it(remote, clock, apply):
    setup = FeishuQRSetup()
    session = await setup.start("alice")

    assert [form["action"] for _, form in remote.requests] == ["init", "begin"]
    assert remote.requests[1][1] == {"action": "begin", "archetype": "PersonalAgent", "auth_method": "client_secret", "request_user_info": "open_id"}
    assert parse_qs(urlsplit(session["qrcode_content"]).query) == {"user_code": ["AB-CD"], "from": ["sdk"], "tp": ["sdk"], "source": ["python-sdk/deerflow"]}
    assert session["expires_in"] == 600
    assert "private-device-code" not in str(session)

    assert (await _poll(setup, session, apply, clock, PENDING, remote=remote))["status"] == "pending"
    assert remote.requests[-1][1] == {"action": "poll", "device_code": "private-device-code"}
    result = await _poll(setup, session, apply, clock, CONFIRMED, remote=remote)

    assert (result["status"], result["binding"], result["provider"]) == ("confirmed", "connected", {"provider": "feishu"})
    assert "top-secret" not in str(result) and "cli_new" not in str(result)
    apply.assert_awaited_once_with(FeishuAppRegistration("cli_new", "top-secret", "https://open.feishu.cn", "ou_scanner"))
    assert "top-secret" not in repr(apply.await_args)

    sent = len(remote.requests)
    clock.now += 60
    assert (await setup.poll("alice", session["id"], apply))["status"] == "confirmed"
    assert len(remote.requests) == sent
    apply.assert_awaited_once()


@pytest.mark.asyncio
async def test_lark_tenant_gets_its_secret_and_api_domain_from_lark(remote, clock, apply):
    setup = FeishuQRSetup()
    session = await setup.start("alice")
    switched = await _poll(setup, session, apply, clock, (400, {"error": "authorization_pending", "user_info": {"tenant_brand": "lark"}}), remote=remote)
    assert switched["status"] == "pending"

    # The switch is followed at once, without waiting for another interval.
    remote.replies.append({"client_id": "cli_lark", "client_secret": "lark-secret"})
    assert (await setup.poll("alice", session["id"], apply))["status"] == "confirmed"
    assert remote.requests[-1][0] == "https://accounts.larksuite.com/oauth/v1/app/registration"
    apply.assert_awaited_once_with(FeishuAppRegistration("cli_lark", "lark-secret", "https://open.larksuite.com", None))


@pytest.mark.asyncio
async def test_browser_cannot_poll_faster_than_the_provider_allows(remote, clock, apply):
    setup = FeishuQRSetup()
    session = await setup.start("alice")
    assert (await setup.poll("alice", session["id"], apply))["status"] == "pending"
    assert len(remote.requests) == 2

    slowed = await _poll(setup, session, apply, clock, (400, {"error": "slow_down"}), remote=remote)
    assert slowed["poll_interval"] == 10
    clock.now += 9
    await setup.poll("alice", session["id"], apply)
    assert len(remote.requests) == 3
    clock.now += 1
    remote.replies.append(PENDING)
    await setup.poll("alice", session["id"], apply)
    assert len(remote.requests) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "status", "error"),
    [
        ((400, {"error": "access_denied"}), "failed", "denied"),
        ((400, {"error": "expired_token"}), "expired", None),
        ((400, {"error": "invalid_grant"}), "failed", "invalid_response"),
        ({"client_id": "cli_without_secret"}, "failed", "invalid_response"),
        (b"<html>", "failed", "invalid_response"),
        (b"[]", "failed", "invalid_response"),
        (b'"' + b"x" * (64 * 1024) + b'"', "failed", "invalid_response"),
        (httpx.ReadTimeout("private-device-code"), "pending", "network"),
        ((503, {}), "pending", "network"),
        ((429, {}), "pending", "network"),
    ],
)
async def test_unsuccessful_polls_never_apply(remote, clock, apply, caplog, reply, status, error):
    setup = FeishuQRSetup()
    session = await setup.start("alice")
    result = await _poll(setup, session, apply, clock, reply, remote=remote)
    assert (result["status"], result["error"]) == (status, error)
    assert "private-device-code" not in caplog.text
    apply.assert_not_awaited()
    if status == "pending":
        assert (await _poll(setup, session, apply, clock, CONFIRMED, remote=remote))["error"] is None
        apply.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "replies",
    [
        [{"supported_auth_methods": ["private_key_jwt"]}],
        [httpx.ConnectError("offline")],
        [INIT, {**BEGIN, "device_code": ""}],
        [INIT, {**BEGIN, "verification_uri_complete": "http://open.feishu.cn/page"}],
        [INIT, {**BEGIN, "verification_uri_complete": "https://open.feishu.cn.evil.example/page"}],
        [INIT, {**BEGIN, "verification_uri_complete": "https://user@open.feishu.cn/page"}],
        [INIT, {**BEGIN, "verification_uri_complete": "https://open.feishu.cn/" + "x" * 2048}],
    ],
)
async def test_unusable_registration_is_not_offered_as_a_code(remote, replies):
    remote.replies = replies
    with pytest.raises(QRLoginError) as error:
        await FeishuQRSetup().start("alice")
    assert error.value.status_code == 502
    assert remote.replies == []


@pytest.mark.asyncio
async def test_session_belongs_to_the_admin_who_started_it(remote, clock, apply):
    setup = FeishuQRSetup()
    session = await setup.start("alice")
    for action, status in [(setup.poll("bob", session["id"], apply), 404), (setup.cancel("bob", session["id"]), 404), (setup.start("bob"), 409)]:
        with pytest.raises(QRLoginError) as error:
            await action
        assert error.value.status_code == status

    clock.now += 600
    assert (await setup.poll("alice", session["id"], apply))["status"] == "expired"
    remote.replies.extend([INIT, BEGIN])
    assert (await setup.start("bob"))["status"] == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("interruption", ["cancel", "manual_save", "expiry"])
async def test_late_confirmation_is_fenced(remote, clock, apply, interruption):
    setup = FeishuQRSetup()
    session = await setup.start("alice")
    entered, release = asyncio.Event(), asyncio.Event()

    async def confirm_late():
        entered.set()
        await release.wait()
        return CONFIRMED

    poll = asyncio.create_task(_poll(setup, session, apply, clock, confirm_late, remote=remote))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        if interruption == "cancel":
            await setup.cancel("alice", session["id"])
        elif interruption == "manual_save":
            async with setup.mutation():
                pass
        else:
            clock.now += 600
    finally:
        release.set()
    if interruption == "expiry":
        assert (await poll)["status"] == "expired"
    else:
        with pytest.raises(QRLoginError):
            await poll
    apply.assert_not_awaited()


@pytest.mark.asyncio
async def test_failed_apply_is_not_repeated_or_exposed(remote, clock, apply, caplog):
    setup = FeishuQRSetup()
    session = await setup.start("alice")
    apply.side_effect = RuntimeError("top-secret")
    with pytest.raises(QRLoginError) as error:
        await _poll(setup, session, apply, clock, CONFIRMED, remote=remote)
    assert "top-secret" not in str(error.value) and "top-secret" not in caplog.text
    clock.now += 60
    assert (await setup.poll("alice", session["id"], apply))["status"] == "failed"
    apply.assert_awaited_once()
