# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Salt Edge Account Information (AIS) API v6 client (bank-feed pull).

A thin async client over the Salt Edge REST API. Underscore-prefixed so it stays out of
model discovery — the `SaltEdgeBankFeed` model owns credentials and orchestration; this
owns the wire protocol only. Auth is the `App-id` + `Secret` header pair on every request
(the same base URL serves test "fake providers" and live banks — the widget picks which).

Request signing is optional: Test/Pending apps may call unsigned, but a Live app must
sign each request with its RSA private key. When a PEM key is supplied, every request
carries `Expires-at` (unix ts, now + 60s) and a base64 `Signature` — an RSA-SHA256
(PKCS#1 v1.5) signature over `"{expires_at}|{METHOD}|{full_url}|{raw_body_or_empty}"`.

Nothing here reads the ORM or env; the model passes credentials + base URL in, so this
class stays unit-testable with a mocked transport.
"""

import asyncio
import base64
import json
import logging
import time
from urllib.parse import urlencode

# outbound: the transport only — built with the host from api_base_url, which refuses a Live connection in a copy.
import httpx

logger = logging.getLogger(__name__)

# Single base URL — Salt Edge has no separate sandbox host; test connections use the
# widget's "fake providers" against the same endpoint.
SALTEDGE_BASE_URL = "https://www.saltedge.com/api/v6"

# Consent scopes requested for a bank-feed connection, in API v6's vocabulary
# (`holder_info` | `accounts` | `transactions`). v5's `account_details` /
# `transactions_details` are NOT v6 values — sending them is refused. `accounts` covers
# both the `accounts` and `balance` fetch scopes.
SALTEDGE_CONSENT_SCOPES = ["accounts", "transactions"]
# What Salt Edge should fetch once the user authorises the connection (v6:
# `holder_info` | `accounts` | `balance` | `transactions`). `balance` is what lets the sync
# hold the bank's own balance against the imported statements.
SALTEDGE_FETCH_SCOPES = ["accounts", "balance", "transactions"]


class SaltEdgeError(Exception):
    """A terminal Salt Edge API failure. Carries Salt Edge's structured error so the
    caller can surface the real reason (and detect e.g. `DuplicatedCustomer`, or a
    consent/inactive class that means the connection must be re-authorised)."""

    def __init__(self, message, *, status_code=None, error_class=None, request_id=None):
        super().__init__(message)
        self.status_code = status_code
        self.error_class = error_class
        self.request_id = request_id

    @property
    def reason(self) -> str:
        return str(self)


class SaltEdgeClient:
    _MAX_RETRIES = 4
    _BACKOFF_BASE_S = 1.0
    _TIMEOUT_S = 40.0

    def __init__(self, *, app_id, secret, private_key=None, base_url=SALTEDGE_BASE_URL):
        self.app_id = app_id
        self.secret = secret
        # PEM-encoded RSA private key (str) or None — signing is optional for Test apps.
        self.private_key = private_key or None
        self.base_url = base_url.rstrip("/")

    # --- transport -------------------------------------------------------------

    def _full_url(self, path: str, params: dict | None) -> str:
        url = f"{self.base_url}{path}"
        if params:
            url = f"{url}?{urlencode(params)}"
        return url

    def _headers(self, method: str, url: str, body_str: str) -> dict:
        headers = {
            "App-id": self.app_id,
            "Secret": self.secret,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.private_key:
            expires_at = int(time.time()) + 60
            message = f"{expires_at}|{method.upper()}|{url}|{body_str}"
            headers["Expires-at"] = str(expires_at)
            headers["Signature"] = self._sign(message)
        return headers

    def _sign(self, message: str) -> str:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding

        private_key = serialization.load_pem_private_key(
            self.private_key.encode("utf-8"), password=None
        )
        signature = private_key.sign(
            message.encode("utf-8"), padding.PKCS1v15(), hashes.SHA256()
        )
        return base64.b64encode(signature).decode("ascii")

    async def _request(self, method: str, path: str, *, params: dict | None = None,
                       payload: dict | None = None) -> dict:
        method = method.upper()
        url = self._full_url(path, params)
        # The signed string must match the exact bytes sent, so serialise once here and
        # send that same string as the request body.
        body_str = json.dumps(payload) if payload is not None else ""
        last_error = None
        for attempt in range(self._MAX_RETRIES):
            # Re-sign each attempt so `Expires-at` never lapses during a backoff.
            headers = self._headers(method, url, body_str)
            try:
                async with httpx.AsyncClient(timeout=self._TIMEOUT_S) as client:
                    resp = await client.request(
                        method,
                        url,
                        content=body_str.encode("utf-8") if body_str else None,
                        headers=headers,
                    )
            except httpx.RequestError as exc:
                last_error = SaltEdgeError(f"Salt Edge request failed: {exc}")
                await self._backoff(attempt)
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                last_error = self._error(resp)
                await self._backoff(attempt)
                continue
            if resp.status_code >= 400:
                raise self._error(resp)
            return resp.json() if resp.content else {}
        raise last_error or SaltEdgeError("Salt Edge request failed after retries")

    async def _backoff(self, attempt):
        await asyncio.sleep(self._BACKOFF_BASE_S * (2 ** attempt))

    @staticmethod
    def _error(resp) -> "SaltEdgeError":
        try:
            body = resp.json()
        except Exception:
            body = {}
        error = body.get("error") or {}
        return SaltEdgeError(
            error.get("message") or f"Salt Edge error {resp.status_code}",
            status_code=resp.status_code,
            error_class=error.get("class"),
            request_id=error.get("request_id"),
        )

    # --- customers -------------------------------------------------------------

    async def create_customer(self, identifier: str) -> dict:
        return await self._request("POST", "/customers", payload={"data": {"identifier": identifier}})

    async def list_customers(self, *, from_id=None) -> dict:
        params = {}
        if from_id:
            params["from_id"] = from_id
        return await self._request("GET", "/customers", params=params or None)

    # --- connect ---------------------------------------------------------------

    async def create_connect_session(self, *, customer_id, return_to,
                                     consent_scopes=None, fetch_scopes=None) -> dict:
        payload = {
            "data": {
                "customer_id": customer_id,
                "consent": {"scopes": consent_scopes or SALTEDGE_CONSENT_SCOPES},
                "attempt": {
                    "return_to": return_to,
                    "fetch_scopes": fetch_scopes or SALTEDGE_FETCH_SCOPES,
                },
                # Without these the return URL carries nothing, and the callback can only
                # guess which of the customer's connections the user just made.
                "return_connection_id": True,
                "return_error_class": True,
                # A Client's connections default to NO automatic refresh: the first fetch
                # would be the last, and every later pull would re-read the same frozen
                # data while reporting success.
                "automatic_refresh": True,
            }
        }
        return await self._request("POST", "/connections/connect", payload=payload)

    async def list_connections(self, *, customer_id, from_id=None) -> dict:
        params = {"customer_id": customer_id}
        if from_id:
            params["from_id"] = from_id
        return await self._request("GET", "/connections", params=params)

    async def show_connection(self, connection_id: str) -> dict:
        return await self._request("GET", f"/connections/{connection_id}")

    async def delete_connection(self, connection_id: str) -> dict:
        return await self._request("DELETE", f"/connections/{connection_id}")

    # --- data ------------------------------------------------------------------

    async def list_accounts(self, *, connection_id, from_id=None) -> dict:
        params = {"connection_id": connection_id}
        if from_id:
            params["from_id"] = from_id
        return await self._request("GET", "/accounts", params=params)

    async def list_transactions(self, *, connection_id, account_id, from_id=None) -> dict:
        params = {"connection_id": connection_id, "account_id": account_id}
        if from_id:
            params["from_id"] = from_id
        return await self._request("GET", "/transactions", params=params)
