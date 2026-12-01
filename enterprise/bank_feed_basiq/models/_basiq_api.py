# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Basiq API client (bank-feed pull).

A thin async client over the Basiq REST API (Australia & New Zealand CDR open banking).
Underscore-prefixed so it stays out of model discovery — the `BasiqBankFeed` model owns
credentials and orchestration; this owns the wire protocol only.

Auth is two-legged on the SAME `POST /token` endpoint: the API key is sent verbatim as
`Authorization: Basic <API_KEY>` (it is NOT re-base64'd — Basiq issues the key already
encoded), with a form body selecting the scope:

  * `scope=SERVER_ACCESS`                → a backend token (list users/connections/txns).
  * `scope=CLIENT_ACCESS&userId=<id>`    → a user-bound token for the hosted Consent UI.

Every resource call carries `basiq-version: 3.0` and `Authorization: Bearer <token>`.

Nothing here reads the ORM or env; the model passes the api key + base URL in, so this
class stays unit-testable with a mocked transport.
"""

import asyncio
import logging

# outbound: the transport only — built with the host from api_base_url, which refuses a Live connection in a copy.
import httpx

logger = logging.getLogger(__name__)

BASIQ_BASE_URL = "https://au-api.basiq.io"
BASIQ_VERSION = "3.0"


class BasiqError(Exception):
    """A terminal Basiq API failure. Carries Basiq's structured error so the caller can
    surface the real reason (and detect a consent/reauth condition via the status code
    or error code)."""

    def __init__(self, message, *, status_code=None, error_code=None, correlation_id=None):
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code
        self.correlation_id = correlation_id

    @property
    def reason(self) -> str:
        return str(self)


class BasiqClient:
    _MAX_RETRIES = 4
    _BACKOFF_BASE_S = 1.0
    _TIMEOUT_S = 40.0

    def __init__(self, *, api_key, base_url=BASIQ_BASE_URL):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")

    def _url(self, path: str) -> str:
        # Absolute URLs (e.g. a `links.next` pagination cursor) pass through verbatim.
        if path.startswith("http://") or path.startswith("https://"):
            return path
        return f"{self.base_url}{path}"

    async def _request(self, method, path, *, token=None, use_basic=False,
                       form=None, json_body=None) -> dict:
        url = self._url(path)
        headers = {"basiq-version": BASIQ_VERSION, "Accept": "application/json"}
        if use_basic:
            headers["Authorization"] = f"Basic {self.api_key}"
        elif token:
            headers["Authorization"] = f"Bearer {token}"
        if form is not None:
            headers["Content-Type"] = "application/x-www-form-urlencoded"

        last_error = None
        for attempt in range(self._MAX_RETRIES):
            try:
                async with httpx.AsyncClient(timeout=self._TIMEOUT_S) as client:
                    resp = await client.request(
                        method, url, headers=headers, data=form, json=json_body
                    )
            except httpx.RequestError as exc:
                last_error = BasiqError(f"Basiq request failed: {exc}")
                await self._backoff(attempt)
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                last_error = self._error(resp)
                await self._backoff(attempt)
                continue
            if resp.status_code >= 400:
                raise self._error(resp)
            return resp.json() if resp.content else {}
        raise last_error or BasiqError("Basiq request failed after retries")

    async def _backoff(self, attempt):
        await asyncio.sleep(self._BACKOFF_BASE_S * (2 ** attempt))

    @staticmethod
    def _error(resp) -> "BasiqError":
        try:
            body = resp.json()
        except Exception:
            body = {}
        code = None
        detail = None
        for item in (body.get("data") or []):
            code = item.get("code") or code
            detail = item.get("detail") or item.get("title") or detail
        return BasiqError(
            detail or f"Basiq error {resp.status_code}",
            status_code=resp.status_code,
            error_code=code,
            correlation_id=body.get("correlationId"),
        )

    # --- auth ------------------------------------------------------------------

    async def token(self, scope: str, user_id: str | None = None) -> dict:
        """Mint an access token. `scope` is SERVER_ACCESS (backend) or CLIENT_ACCESS
        (bound to `user_id`, for the hosted Consent UI)."""
        form = {"scope": scope}
        if user_id:
            form["userId"] = user_id
        return await self._request("POST", "/token", use_basic=True, form=form)

    # --- resources -------------------------------------------------------------

    async def create_user(self, token: str, *, email: str) -> dict:
        return await self._request("POST", "/users", token=token, json_body={"email": email})

    async def get_connections(self, token: str, user_id: str) -> dict:
        return await self._request("GET", f"/users/{user_id}/connections", token=token)

    async def get_accounts(self, token: str, user_id: str) -> dict:
        return await self._request("GET", f"/users/{user_id}/accounts", token=token)

    async def get(self, token: str, url: str) -> dict:
        """GET an arbitrary path or absolute URL (used to follow `links.next` verbatim)."""
        return await self._request("GET", url, token=token)

    async def get_connection(self, token: str, user_id: str, connection_id: str) -> dict:
        return await self._request("GET", f"/users/{user_id}/connections/{connection_id}", token=token)

    async def refresh_connection(self, token: str, user_id: str, connection_id: str) -> dict:
        """Ask Basiq to re-fetch one connection's data from the bank (a job)."""
        return await self._request(
            "POST", f"/users/{user_id}/connections/{connection_id}/refresh", token=token
        )

    async def get_job(self, token: str, job_id: str) -> dict:
        """A connect/refresh job: its `steps` and, under `links.source`, the connection."""
        return await self._request("GET", f"/jobs/{job_id}", token=token)

    async def delete_connection(self, token: str, user_id: str, connection_id: str) -> dict:
        return await self._request(
            "DELETE", f"/users/{user_id}/connections/{connection_id}", token=token
        )
