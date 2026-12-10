"""Async REST client for the Zeeda (GWM) cloud API.

Reverse-engineered from the official ZEEDA app (``com.wxzd.zdjczb`` 1.4.0).

Flow: resolve the regional server for the account's time zone, log in with
email + AES-encrypted password, then every call carries the ``Authorization``
token and the ``{"accessType":"android","data":...}`` envelope. ``data`` is an
object for some endpoints and a bare string for others — see each method.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import aiohttp
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .const import (
    AES_IV,
    AES_KEY,
    BOOTSTRAP_URL,
    HISTORY_MAX_PAGES,
    HISTORY_PAGE_SIZE,
    PATH_CHARGE_ORDERS,
    PATH_CHARGING_DURATION,
    PATH_CURRENT_LIST,
    PATH_LOGIN,
    PATH_MONTHLY_DATA,
    PATH_POINT_DETAIL,
    PATH_POINT_SETTING,
    PATH_SERVER_BY_TZ,
    PATH_STATUS_INFO,
    PATH_USER_CHARGE,
    PATH_USER_INFO,
    USER_AGENT,
)

_LOGGER = logging.getLogger(__name__)

_TIMEOUT = aiohttp.ClientTimeout(total=30)


class ZeedaError(Exception):
    """Base error for the Zeeda API."""


class ZeedaConnectionError(ZeedaError):
    """The Zeeda server could not be reached or returned an invalid response."""


class ZeedaAuthError(ZeedaError):
    """Login rejected (wrong credentials, or account on another server)."""


class ZeedaApiError(ZeedaError):
    """The server returned a non-success business code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class ZeedaCommandError(ZeedaError):
    """The charger rejected a control command (WebSocket ack with success=false)."""


def encrypt_password(plaintext: str) -> str:
    """AES-128/CBC/PKCS5 encrypt and return UPPERCASE hex, exactly like the app."""
    raw = plaintext.encode("utf-8")
    pad = 16 - (len(raw) % 16)
    raw += bytes([pad]) * pad
    enc = Cipher(algorithms.AES(AES_KEY), modes.CBC(AES_IV)).encryptor()
    return (enc.update(raw) + enc.finalize()).hex().upper()


@dataclass
class Session:
    base_url: str
    token: str
    user_id: int
    org_id: int
    expire_time: int


class ZeedaApi:
    """Stateless-ish REST client; holds the resolved server + token."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        language: str = "en",
        on_token_updated: Callable[[str], None] | None = None,
    ) -> None:
        self._http = session
        self._language = language
        self._on_token_updated = on_token_updated
        self.base_url: str | None = None
        self.token: str | None = None

    async def _post(
        self,
        path: str,
        data: Any,
        *,
        base: str | None = None,
        page: dict[str, int] | None = None,
    ) -> Any:
        base_url = base or self.base_url
        if base_url is None:
            raise ZeedaError("No base URL resolved; call resolve_server()/login() first")
        url = base_url.rstrip("/") + "/" + path.lstrip("/")
        headers = {
            "Content-Type": "application/json",
            "Language": self._language,
            "accessType": "android",
            "User-Agent": USER_AGENT,
        }
        if self.token:
            headers["Authorization"] = self.token
        body = {"accessType": "android", "data": data}
        if page is not None:
            body["page"] = page
        try:
            async with self._http.post(
                url, json=body, headers=headers, timeout=_TIMEOUT
            ) as resp:
                resp.raise_for_status()
                # The app also captures a token refreshed via the Authorization header.
                auth = resp.headers.get("Authorization")
                if auth and auth != self.token:
                    previous_token = self.token
                    self.token = auth
                    if previous_token is not None and self._on_token_updated:
                        self._on_token_updated(auth)
                payload = await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as err:
            raise ZeedaConnectionError(f"Request to {path} failed: {err}") from err
        if not isinstance(payload, dict):
            return payload
        if payload.get("success"):
            return payload.get("data")
        code = str(payload.get("code"))
        message = payload.get("message") or "request failed"
        # BUSS100001 == bad credentials / unknown account; others are generic.
        if code == "0001" or payload.get("messageCode") == "BUSS100001":
            raise ZeedaAuthError(message)
        raise ZeedaApiError(code, message)

    # -- bootstrap ------------------------------------------------------------
    async def resolve_server(self, timezone: str) -> str:
        """Ask the bootstrap host which backend serves this time zone."""
        data = await self._post(PATH_SERVER_BY_TZ, timezone, base=BOOTSTRAP_URL)
        server_url = None
        if isinstance(data, dict):
            server_url = data.get("serverUrl") or data.get("server_url") or data.get("url")
        elif isinstance(data, str):
            server_url = data
        if not server_url:
            raise ZeedaError(f"getServerUrlByTimeZone returned no serverUrl: {data!r}")
        self.base_url = server_url.rstrip("/") + "/"
        return self.base_url

    # -- auth -----------------------------------------------------------------
    async def login(self, account: str, password: str, timezone: str) -> Session:
        """Resolve the server, then authenticate; returns a Session.

        ``account`` may be an email or a phone number. The app only ships email
        login (accountType "email"); phone ("phone") is best-effort — the server
        decides, and a rejection surfaces as an auth error like any bad login.
        """
        await self.resolve_server(timezone)
        self.token = None
        account = account.strip()
        account_type = "email" if "@" in account else "phone"
        data = await self._post(
            PATH_LOGIN,
            {
                "account": account,
                "accountType": account_type,
                "password": encrypt_password(password.strip()),
            },
        )
        token = (data or {}).get("token")
        if token:
            self.token = token
        if not self.token:
            raise ZeedaAuthError("login succeeded but no token was returned")
        info = (data or {}).get("loginUserInfo") or {}
        assert self.base_url is not None
        return Session(
            base_url=self.base_url,
            token=self.token,
            user_id=int(info.get("userId", 0)),
            org_id=int(info.get("orgId", 0)),
            expire_time=int((data or {}).get("expireTime", 0)),
        )

    def restore(self, session: Session) -> None:
        """Reuse a previously obtained session (skip re-login)."""
        self.base_url = session.base_url
        self.token = session.token

    # -- reads ----------------------------------------------------------------
    async def get_user_info(self) -> dict[str, Any]:
        return await self._post(PATH_USER_INFO, self.token)

    async def get_user_charge(self, user_id: int, org_id: int) -> list[dict[str, Any]]:
        data = await self._post(PATH_USER_CHARGE, {"userId": user_id, "orgId": org_id})
        return data or []

    async def get_point_detail(self, code: str) -> dict[str, Any]:
        return await self._post(PATH_POINT_DETAIL, code)

    async def get_status_info(self, code: str, connector_id: int = 1) -> dict[str, Any]:
        return await self._post(
            PATH_STATUS_INFO, {"deviceCode": code, "connectorId": connector_id}
        )

    async def get_point_setting(self, code: str) -> dict[str, Any]:
        return await self._post(PATH_POINT_SETTING, code)

    async def get_current_list(self, code: str) -> list[str]:
        data = await self._post(PATH_CURRENT_LIST, code)
        return [str(x) for x in (data or [])]

    async def get_charging_duration(self, code: str) -> str | None:
        return await self._post(PATH_CHARGING_DURATION, code)

    async def get_monthly_data(self, user_id: int, month: str) -> dict[str, Any]:
        """Totals for a month ("YYYY-MM"): chargeAmount, chargeCount, chargeDuration."""
        data = await self._post(
            PATH_MONTHLY_DATA, {"uid": user_id, "checkTime": f"{month}-01"}
        )
        return data or {}

    async def get_charge_orders(
        self, user_id: int, month: str
    ) -> list[dict[str, Any]]:
        """All charging sessions of a month ("YYYY-MM"), following the pages."""
        orders: dict[str, dict[str, Any]] = {}
        for index in range(HISTORY_MAX_PAGES):
            items = await self._post(
                PATH_CHARGE_ORDERS,
                {"uid": user_id, "checkTime": f"{month}-01"},
                page={"pageIndex": index, "pageSize": HISTORY_PAGE_SIZE, "total": 0},
            )
            items = items or []
            for item in items:
                key = item.get("chargePointOrderNo") or (
                    f"{item.get('transactionId')}-{item.get('beginTimeStamp')}"
                )
                orders.setdefault(str(key), item)
            if len(items) < HISTORY_PAGE_SIZE:
                break
        return list(orders.values())
