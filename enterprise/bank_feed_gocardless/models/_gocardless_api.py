# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""GoCardless Bank Account Data API client (bank-feed pull).

A thin async client over the GoCardless Bank Account Data REST API (formerly Nordigen).
Underscore-prefixed so it stays out of model discovery — the `GoCardlessBankFeed` model
owns credentials, token caching and orchestration; this owns the wire protocol only.

Two things are specific to this API and easy to get wrong:

  * There is ONE environment (no sandbox host). Sandbox testing is done against the real
    host using the reserved institution id ``SANDBOXFINANCE_SFIN0000``.
  * EVERY path needs a TRAILING SLASH. Without it the API responds with a 301 redirect
    that drops the request body and the ``Authorization`` header, so the retried call
    silently fails. All paths below therefore end in ``/`` and query params are passed
    separately (httpx appends ``?...`` after the slash).

Auth is a short-lived bearer token minted from a secret id + secret key via
``/token/new/``; every other call carries ``Authorization: Bearer <access>``. The model
mints and caches the token, then constructs this client with it — nothing here reads the
ORM or env, so the class stays unit-testable with a mocked transport.
"""

import asyncio
import logging

# outbound: the transport only — built with the host from api_base_url, which refuses a Live connection in a copy.
import httpx

logger = logging.getLogger(__name__)

# Single environment — no separate sandbox host (sandbox = institution SANDBOXFINANCE_SFIN0000).
GOCARDLESS_BASE_URL = "https://bankaccountdata.gocardless.com/api/v2"


class GoCardlessError(Exception):
    """A terminal GoCardless API failure. Carries the structured error body
    (``summary``/``detail``/``status_code``) so the caller can surface the real reason
    and detect rate-limit (429) / expired-consent conditions."""

    def __init__(self, message, *, status_code=None, summary=None, detail=None):
        super().__init__(message)
        self.status_code = status_code
        self.summary = summary
        self.detail = detail

    @property
    def reason(self) -> str:
        return str(self)


class GoCardlessClient:
    _MAX_RETRIES = 4
    _BACKOFF_BASE_S = 1.0
    _TIMEOUT_S = 40.0

    def __init__(self, *, base_url, token=None):
        self.base_url = base_url.rstrip("/")
        self.token = token

    async def _request(self, method: str, path: str, *, json=None, params=None, auth=True) -> dict | list:
        # Every path must keep its trailing slash — a slashless path 301-redirects and
        # drops the body/auth on the follow-up.
        assert path.endswith("/"), "GoCardless paths must end with a trailing slash"
        url = f"{self.base_url}{path}"
        headers = {"Accept": "application/json"}
        if json is not None:
            headers["Content-Type"] = "application/json"
        if auth:
            headers["Authorization"] = f"Bearer {self.token}"
        last_error = None
        for attempt in range(self._MAX_RETRIES):
            try:
                async with httpx.AsyncClient(timeout=self._TIMEOUT_S) as client:
                    resp = await client.request(method, url, json=json, params=params, headers=headers)
            except httpx.RequestError as exc:
                last_error = GoCardlessError(f"GoCardless request failed: {exc}")
                await self._backoff(attempt)
                continue
            if resp.status_code == 429 or resp.status_code >= 500:
                last_error = self._error(resp)
                await self._backoff(attempt)
                continue
            if resp.status_code >= 400:
                raise self._error(resp)
            return resp.json() if resp.content else {}
        raise last_error or GoCardlessError("GoCardless request failed after retries")

    async def _backoff(self, attempt):
        await asyncio.sleep(self._BACKOFF_BASE_S * (2 ** attempt))

    @staticmethod
    def _error(resp) -> "GoCardlessError":
        try:
            body = resp.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        summary = body.get("summary")
        detail = body.get("detail")
        message = detail or summary or f"GoCardless error {resp.status_code}"
        return GoCardlessError(
            message,
            status_code=body.get("status_code") or resp.status_code,
            summary=summary,
            detail=detail,
        )

    # --- auth ------------------------------------------------------------------

    async def new_token(self, secret_id: str, secret_key: str) -> dict:
        """Mint a bearer token from the API credentials. → {access, access_expires,
        refresh, refresh_expires}. No bearer header on this call."""
        return await self._request(
            "POST", "/token/new/",
            json={"secret_id": secret_id, "secret_key": secret_key},
            auth=False,
        )

    # --- institutions ----------------------------------------------------------

    async def list_institutions(self, country: str) -> list:
        """Banks selectable for `country` (ISO-3166 alpha-2, lowercase). → [{id, name,
        bic, logo}]."""
        return await self._request("GET", "/institutions/", params={"country": country})

    # --- requisitions (connect) ------------------------------------------------

    async def create_requisition(self, *, institution_id: str, redirect: str,
                                 reference: str, user_language: str = "EN") -> dict:
        """Start a requisition (hosted bank-auth session). → {id, link, status}."""
        return await self._request(
            "POST", "/requisitions/",
            json={
                "institution_id": institution_id,
                "redirect": redirect,
                "reference": reference,
                "user_language": user_language,
            },
        )

    async def get_requisition(self, requisition_id: str) -> dict:
        """→ {status, accounts:[ids], ...}. status == 'LN' means linked/authorised."""
        return await self._request("GET", f"/requisitions/{requisition_id}/")

    async def delete_requisition(self, requisition_id: str) -> dict:
        return await self._request("DELETE", f"/requisitions/{requisition_id}/")

    # --- accounts + transactions -----------------------------------------------

    async def get_account(self, account_id: str) -> dict:
        """→ {iban, currency, owner_name, institution_id, status}."""
        return await self._request("GET", f"/accounts/{account_id}/")

    async def get_account_details(self, account_id: str) -> dict:
        """→ {account: {name, product, ...}}."""
        return await self._request("GET", f"/accounts/{account_id}/details/")

    async def get_transactions(self, account_id: str, *, date_from=None) -> dict:
        """→ {transactions: {booked: [...], pending: [...]}}."""
        params = {}
        if date_from:
            params["date_from"] = date_from
        return await self._request(
            "GET", f"/accounts/{account_id}/transactions/", params=params or None
        )

    async def get_balances(self, account_id: str) -> dict:
        """→ {balances: [{balanceAmount: {amount, currency}, balanceType}]}."""
        return await self._request("GET", f"/accounts/{account_id}/balances/")
