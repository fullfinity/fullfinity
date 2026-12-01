# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Plaid API client (bank-feed pull).

A thin async client over the Plaid REST API. Underscore-prefixed so it stays out of
model discovery — the `PlaidBankFeed` model owns credentials and orchestration; this owns
the wire protocol only. Auth is client_id + secret in the JSON body (no OAuth dance);
the same client works against sandbox or production by base URL.

Nothing here reads the ORM or env; the model passes credentials + base URL in, so this
class stays unit-testable with a mocked transport.
"""

import asyncio
import logging

# outbound: the transport only — built with the host from api_base_url, which refuses a Live connection in a copy.
import httpx

logger = logging.getLogger(__name__)

PLAID_SANDBOX = "https://sandbox.plaid.com"
PLAID_PRODUCTION = "https://production.plaid.com"

# Countries Plaid supports for the transactions product (link token country_codes).
PLAID_COUNTRIES = [
    "US", "CA", "GB", "IE", "FR", "ES", "NL", "DE", "IT", "PL",
    "DK", "NO", "SE", "EE", "LT", "LV", "PT", "BE", "AT", "FI",
]


class PlaidError(Exception):
    """A terminal Plaid API failure. Carries Plaid's structured error so the caller can
    surface the real reason (and detect ITEM_LOGIN_REQUIRED → reconnect)."""

    def __init__(self, message, *, status_code=None, error_type=None, error_code=None):
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type
        self.error_code = error_code

    @property
    def reason(self) -> str:
        return str(self)


class PlaidClient:
    _MAX_RETRIES = 4
    _BACKOFF_BASE_S = 1.0
    _TIMEOUT_S = 40.0

    def __init__(self, *, client_id, secret, base_url):
        self.client_id = client_id
        self.secret = secret
        self.base_url = base_url

    async def _post(self, path: str, payload: dict) -> dict:
        url = f"{self.base_url}{path}"
        body = {"client_id": self.client_id, "secret": self.secret, **payload}
        last_error = None
        for attempt in range(self._MAX_RETRIES):
            try:
                async with httpx.AsyncClient(timeout=self._TIMEOUT_S) as client:
                    resp = await client.post(url, json=body, headers={"Content-Type": "application/json"})
            except httpx.RequestError as exc:
                last_error = PlaidError(f"Plaid request failed: {exc}")
                await self._backoff(attempt)
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                last_error = self._error(resp)
                await self._backoff(attempt)
                continue
            if resp.status_code >= 400:
                raise self._error(resp)
            return resp.json() if resp.content else {}
        raise last_error or PlaidError("Plaid request failed after retries")

    async def _backoff(self, attempt):
        await asyncio.sleep(self._BACKOFF_BASE_S * (2 ** attempt))

    @staticmethod
    def _error(resp) -> "PlaidError":
        try:
            body = resp.json()
        except Exception:
            body = {}
        return PlaidError(
            body.get("error_message") or f"Plaid error {resp.status_code}",
            status_code=resp.status_code,
            error_type=body.get("error_type"),
            error_code=body.get("error_code"),
        )

    # --- Link (hosted) ---------------------------------------------------------

    async def link_token_create(self, *, client_name, client_user_id, country_codes,
                                webhook=None, redirect_uri=None, access_token=None,
                                hosted=True, completion_redirect_uri=None):
        """Create a link token. With `hosted=True` the response carries a
        `hosted_link_url` we redirect the user to (no Link.js). Pass `access_token` for
        update mode (re-auth) — omit `products` in that case."""
        payload = {
            "client_name": client_name,
            "language": "en",
            "country_codes": country_codes,
            "user": {"client_user_id": client_user_id},
        }
        if access_token:
            payload["access_token"] = access_token  # update mode
        else:
            payload["products"] = ["transactions"]
        if webhook:
            payload["webhook"] = webhook
        if redirect_uri:
            payload["redirect_uri"] = redirect_uri
        if hosted:
            hl = {}
            if completion_redirect_uri:
                hl["completion_redirect_uri"] = completion_redirect_uri
            payload["hosted_link"] = hl
        return await self._post("/link/token/create", payload)

    async def link_token_get(self, link_token: str) -> dict:
        """Retrieve a Link session's results (Hosted Link has no client callback — the
        public token is read from here)."""
        return await self._post("/link/token/get", {"link_token": link_token})

    async def item_public_token_exchange(self, public_token: str) -> dict:
        return await self._post("/item/public_token/exchange", {"public_token": public_token})

    async def accounts_get(self, access_token: str) -> dict:
        return await self._post("/accounts/get", {"access_token": access_token})

    async def transactions_sync(self, access_token: str, *, cursor=None, count=500) -> dict:
        payload = {"access_token": access_token, "count": count}
        if cursor:
            payload["cursor"] = cursor
        return await self._post("/transactions/sync", payload)

    async def item_remove(self, access_token: str) -> dict:
        return await self._post("/item/remove", {"access_token": access_token})


def public_token_from_link_get(data: dict) -> str | None:
    """Extract a public token from a `/link/token/get` response, preferring the modern
    `item_add_results` shape and falling back to the legacy `on_success`."""
    for session in data.get("link_sessions", []) or []:
        results = session.get("results") or {}
        for item in results.get("item_add_results", []) or []:
            if item.get("public_token"):
                return item["public_token"]
        on_success = session.get("on_success") or {}
        if on_success.get("public_token"):
            return on_success["public_token"]
    # Some responses surface the results at the top level.
    results = data.get("results") or {}
    for item in results.get("item_add_results", []) or []:
        if item.get("public_token"):
            return item["public_token"]
    return None
