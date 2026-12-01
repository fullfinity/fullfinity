# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""TrueLayer Data API client (bank-feed pull).

A thin async client over the TrueLayer Data API v1 (still documented and supported;
TrueLayer steers NEW integrations to Data v3, a different connected-accounts model).
Underscore-prefixed so it stays out of model discovery — the `TrueLayerBankFeed` model
owns credentials and orchestration;
this owns the wire protocol only. Two hosts back every call: the *auth* host serves the
form-encoded OAuth token endpoints (`/connect/token`), and the *api* host serves the
Bearer-authenticated data endpoints (`/data/v1/...`). Sandbox and production differ only
by those hosts, which the model passes in.

Nothing here reads the ORM or env; the model passes credentials + hosts in, so this
class stays unit-testable with a mocked transport.
"""

import asyncio
import logging

# outbound: the transport only — built with the hosts from api_base_url, which refuses a Live connection in a copy.
import httpx

logger = logging.getLogger(__name__)

# Data API v1 hosts. The hosted-auth dialog and the OAuth token exchange live on the
# `auth` host; account/transaction/balance reads live on the `api` host.
TRUELAYER_AUTH_PRODUCTION = "https://auth.truelayer.com"
TRUELAYER_API_PRODUCTION = "https://api.truelayer.com"
TRUELAYER_AUTH_SANDBOX = "https://auth.truelayer-sandbox.com"
TRUELAYER_API_SANDBOX = "https://api.truelayer-sandbox.com"


class TrueLayerError(Exception):
    """A terminal TrueLayer API failure. Carries TrueLayer's structured error
    (`error` / `error_description`) so the caller can surface the real reason and detect
    an access-revoked consent (403 `access_denied` → reconnect)."""

    def __init__(self, message, *, status_code=None, error=None, error_description=None):
        super().__init__(message)
        self.status_code = status_code
        self.error = error
        self.error_description = error_description

    @property
    def reason(self) -> str:
        return str(self)


class TrueLayerClient:
    _MAX_RETRIES = 4
    _BACKOFF_BASE_S = 1.0
    _TIMEOUT_S = 40.0

    def __init__(self, *, auth_host, api_host):
        self.auth_host = auth_host.rstrip("/")
        self.api_host = api_host.rstrip("/")

    async def _request(self, method: str, url: str, *, data=None, headers=None) -> dict:
        last_error = None
        for attempt in range(self._MAX_RETRIES):
            try:
                async with httpx.AsyncClient(timeout=self._TIMEOUT_S) as client:
                    resp = await client.request(method, url, data=data, headers=headers)
            except httpx.RequestError as exc:
                last_error = TrueLayerError(f"TrueLayer request failed: {exc}")
                await self._backoff(attempt)
                continue
            # 429 (provider_too_many_requests) and 5xx are transient — retry with backoff.
            if resp.status_code == 429 or resp.status_code >= 500:
                last_error = self._error(resp)
                await self._backoff(attempt)
                continue
            if resp.status_code >= 400:
                raise self._error(resp)
            return resp.json() if resp.content else {}
        raise last_error or TrueLayerError("TrueLayer request failed after retries")

    async def _backoff(self, attempt):
        await asyncio.sleep(self._BACKOFF_BASE_S * (2 ** attempt))

    @staticmethod
    def _error(resp) -> "TrueLayerError":
        try:
            body = resp.json()
        except Exception:
            body = {}
        error = body.get("error")
        desc = body.get("error_description")
        return TrueLayerError(
            desc or error or f"TrueLayer error {resp.status_code}",
            status_code=resp.status_code,
            error=error,
            error_description=desc,
        )

    # --- OAuth token (auth host, form-encoded) ---------------------------------

    async def exchange_code(self, *, client_id, client_secret, code, redirect_uri) -> dict:
        """Exchange an authorization code for durable access + refresh tokens."""
        return await self._request(
            "POST",
            f"{self.auth_host}/connect/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "client_secret": client_secret,
                "code": code,
                "redirect_uri": redirect_uri,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )

    async def refresh_access_token(self, *, client_id, client_secret, refresh_token) -> dict:
        """Mint a fresh access token from a stored refresh token."""
        return await self._request(
            "POST",
            f"{self.auth_host}/connect/token",
            data={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "client_secret": client_secret,
                "refresh_token": refresh_token,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )

    # --- data (api host, bearer) -----------------------------------------------

    async def get_accounts(self, access_token: str) -> dict:
        return await self._request(
            "GET",
            f"{self.api_host}/data/v1/accounts",
            headers={"Authorization": f"Bearer {access_token}"},
        )

    async def get_transactions(self, access_token: str, account_id: str, *, date_from, date_to) -> dict:
        return await self._request(
            "GET",
            f"{self.api_host}/data/v1/accounts/{account_id}/transactions"
            f"?from={date_from}&to={date_to}",
            headers={"Authorization": f"Bearer {access_token}"},
        )

    async def get_balance(self, access_token: str, account_id: str) -> dict:
        return await self._request(
            "GET",
            f"{self.api_host}/data/v1/accounts/{account_id}/balance",
            headers={"Authorization": f"Bearer {access_token}"},
        )
