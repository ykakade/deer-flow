"""Scan-to-create setup for Feishu/Lark; the app secret never leaves the server.

This drives the same device-registration protocol as ``lark_oapi.register_app``.
The SDK helper owns its whole polling loop, so it cannot fence a confirmation
that arrives after a cancel or a manual save. Here each browser poll makes at
most one upstream request, and the session decides whether its answer counts.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from app.channels.wechat_qr_login import QRLoginError

logger = logging.getLogger(__name__)

FeishuBrand = Literal["feishu", "lark"]
FeishuBinding = Literal["connected", "not_required", "conflict", "manual"]

_REGISTRATION_URLS: dict[FeishuBrand, str] = {
    "feishu": "https://accounts.feishu.cn/oauth/v1/app/registration",
    "lark": "https://accounts.larksuite.com/oauth/v1/app/registration",
}
_OPEN_API_DOMAINS: dict[FeishuBrand, str] = {
    "feishu": "https://open.feishu.cn",
    "lark": "https://open.larksuite.com",
}
_QR_HOST_SUFFIXES = (".feishu.cn", ".larksuite.com")
_REQUEST_TIMEOUT_SECONDS = 10.0
_MAX_RESPONSE_BYTES = 64 * 1024
_MAX_QR_CONTENT_BYTES = 2048
_MAX_SESSION_SECONDS = 600
_DEFAULT_POLL_SECONDS = 5
_SLOW_DOWN_SECONDS = 5
_MAX_POLL_SECONDS = 60


@dataclass(frozen=True)
class FeishuAppRegistration:
    """A confirmed app. ``open_id`` is the scanning user's ID within that app."""

    app_id: str
    app_secret: str = field(repr=False)
    domain: str
    open_id: str | None


@dataclass(frozen=True)
class FeishuSetupOutcome:
    provider: dict[str, Any]
    binding: FeishuBinding


@dataclass
class _Session:
    owner: str
    id: str = field(default_factory=lambda: secrets.token_urlsafe(32))
    expires_at: float = field(default_factory=lambda: time.monotonic() + _MAX_SESSION_SECONDS)
    status: Literal["pending", "confirmed", "expired", "failed"] = "pending"
    brand: FeishuBrand = "feishu"
    device_code: str = field(default="", repr=False)
    content: str = ""
    interval: int = _DEFAULT_POLL_SECONDS
    next_poll_at: float = 0.0
    provider: dict[str, Any] | None = None
    binding: FeishuBinding | None = None
    error: Literal["network", "invalid_response", "denied"] | None = None
    poll_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def response(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "status": self.status,
            "qrcode_content": self.content,
            "expires_in": max(0, int(self.expires_at - time.monotonic())),
            "poll_interval": self.interval,
            "provider": self.provider,
            "binding": self.binding,
            "error": self.error,
        }


def _seconds(value: Any, default: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return default
    return min(value, maximum)


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _qr_content(value: Any) -> str:
    """The provider's launcher URL, marked as an SDK registration.

    The browser renders this as a QR code for a phone, so only accept HTTPS
    pages that belong to Feishu or Lark.
    """
    parts = urlsplit(_text(value))
    host = parts.hostname or ""
    if parts.scheme != "https" or parts.username or parts.password or not host.endswith(_QR_HOST_SUFFIXES):
        raise ValueError("Invalid Feishu registration URL")
    query = [(key, item) for key, item in parse_qsl(parts.query) if key not in {"from", "tp", "source"}]
    query += [("from", "sdk"), ("tp", "sdk"), ("source", "python-sdk/deerflow")]
    content = urlunsplit(parts._replace(query=urlencode(query)))
    if len(content.encode("utf-8")) > _MAX_QR_CONTENT_BYTES:
        raise ValueError("Feishu registration URL is too long for a QR code")
    return content


class FeishuQRSetup:
    """One process-local session, owned by the admin that started it.

    Upstream requests run outside the mutation lock so that a cancel can fence a
    late confirmation. Saving the app shares the lock with manual setup and
    disconnect. No background task or open client is retained.
    """

    def __init__(self) -> None:
        self.session: _Session | None = None
        self._lock = asyncio.Lock()

    async def request(self, brand: FeishuBrand, form: dict[str, str]) -> dict[str, Any]:
        """One registration call. Raises ``httpx.HTTPError`` or ``ValueError``."""
        # Building a client reads the CA bundle from disk.
        client = await asyncio.to_thread(httpx.AsyncClient, timeout=_REQUEST_TIMEOUT_SECONDS, follow_redirects=False)
        async with client, client.stream("POST", _REGISTRATION_URLS[brand], data=form) as response:
            if response.status_code == 429 or response.status_code >= 500:
                response.raise_for_status()
            # Protocol states such as "authorization_pending" arrive as HTTP 400.
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > _MAX_RESPONSE_BYTES:
                    raise ValueError("Feishu registration response is too large")
        data = json.loads(body)
        if not isinstance(data, dict):
            raise ValueError("Feishu registration response is not an object")
        return data

    def _get(self, owner: str, session_id: str) -> _Session:
        session = self.session
        if session is None or session.id != session_id or session.owner != owner:
            raise QRLoginError("Feishu QR setup session not found. Start again.", 404)
        if session.status == "pending" and time.monotonic() >= session.expires_at:
            session.status = "expired"
        return session

    @asynccontextmanager
    async def mutation(self):
        async with self._lock:
            self.session = None
            yield

    async def start(self, owner: str) -> dict[str, Any]:
        async with self._lock:
            current = self.session
            if current and current.owner != owner and current.status == "pending" and current.expires_at > time.monotonic():
                raise QRLoginError("Another administrator is connecting Feishu. Try again later.", 409)
            session = _Session(owner)
            self.session = session
        try:
            methods = (await self.request("feishu", {"action": "init"})).get("supported_auth_methods")
            if not isinstance(methods, list) or "client_secret" not in methods:
                raise ValueError("Feishu registration does not offer client_secret")
            data = await self.request("feishu", {"action": "begin", "archetype": "PersonalAgent", "auth_method": "client_secret", "request_user_info": "open_id"})
            device_code, content = _text(data.get("device_code")), _qr_content(data.get("verification_uri_complete"))
            if not device_code:
                raise ValueError("Feishu registration returned no device code")
        except (httpx.HTTPError, ValueError) as exc:
            session.status = "failed"
            logger.warning("Feishu QR setup could not start: %s", type(exc).__name__)
            raise QRLoginError("Unable to request a Feishu QR code. Try again.", 502) from None
        async with self._lock:
            self._get(owner, session.id)
            now = time.monotonic()
            session.device_code, session.content = device_code, content
            session.interval = _seconds(data.get("interval"), _DEFAULT_POLL_SECONDS, _MAX_POLL_SECONDS)
            session.expires_at = now + _seconds(data.get("expires_in"), _MAX_SESSION_SECONDS, _MAX_SESSION_SECONDS)
            session.next_poll_at = now + session.interval
            return session.response()

    async def cancel(self, owner: str, session_id: str) -> None:
        async with self._lock:
            self._get(owner, session_id)
            self.session = None

    async def poll(self, owner: str, session_id: str, apply: Callable[[FeishuAppRegistration], Awaitable[FeishuSetupOutcome]]) -> dict[str, Any]:
        session = self._get(owner, session_id)
        async with session.poll_lock:
            session = self._get(owner, session_id)
            # The provider sets the pace; a faster browser reads the last state.
            if session.status != "pending" or time.monotonic() < session.next_poll_at:
                return session.response()
            try:
                data = await self.request(session.brand, {"action": "poll", "device_code": session.device_code})
            except (httpx.HTTPError, ValueError) as exc:
                session = self._get(owner, session_id)
                if session.status == "pending":
                    session.next_poll_at = time.monotonic() + session.interval
                    session.error = "network" if isinstance(exc, httpx.HTTPError) else "invalid_response"
                    if session.error == "invalid_response":
                        session.status = "failed"
                    logger.warning("Feishu QR poll failed: %s", type(exc).__name__)
                return session.response()
            async with self._lock:
                session = self._get(owner, session_id)
                if session.status != "pending":
                    return session.response()
                session.error = None
                session.next_poll_at = time.monotonic() + session.interval
                await self._advance(session, data, apply)
                # Log normalized states only: never URLs, codes, secrets or upstream bodies.
                logger.debug("Feishu QR setup: status=%s binding=%s error=%s", session.status, session.binding, session.error)
                return session.response()

    async def _advance(self, session: _Session, data: dict[str, Any], apply: Callable[[FeishuAppRegistration], Awaitable[FeishuSetupOutcome]]) -> None:
        raw_user = data.get("user_info")
        user: dict[str, Any] = raw_user if isinstance(raw_user, dict) else {}
        is_lark = user.get("tenant_brand") == "lark"
        app_id, app_secret = _text(data.get("client_id")), _text(data.get("client_secret"))
        if app_id and app_secret:
            brand: FeishuBrand = "lark" if is_lark else session.brand
            registration = FeishuAppRegistration(app_id, app_secret, _OPEN_API_DOMAINS[brand], _text(user.get("open_id")) or None)
            # A partial restart must never be repeated by the next poll.
            session.status = "failed"
            try:
                outcome = await apply(registration)
            except Exception as exc:
                logger.warning("Feishu QR credential application failed: %s", type(exc).__name__)
                raise QRLoginError("Unable to save or start Feishu. Start again.", 502) from None
            session.status, session.provider, session.binding = "confirmed", outcome.provider, outcome.binding
            logger.info("Feishu QR credentials saved and channel started: binding=%s", outcome.binding)
            return
        if is_lark and session.brand == "feishu":
            # A Lark tenant scanned the shared code; its secret is issued by Lark.
            session.brand = "lark"
            session.next_poll_at = 0.0
            return
        error = data.get("error")
        if error == "authorization_pending":
            return
        if error == "slow_down":
            session.interval = min(session.interval + _SLOW_DOWN_SECONDS, _MAX_POLL_SECONDS)
            session.next_poll_at = time.monotonic() + session.interval
        elif error == "expired_token":
            session.status = "expired"
        elif error == "access_denied":
            session.status, session.error = "failed", "denied"
        else:
            session.status, session.error = "failed", "invalid_response"
