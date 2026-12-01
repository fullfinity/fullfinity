# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""HMRC Making Tax Digital VAT API v1.0 — the wire protocol only.

Underscore-prefixed so it stays out of model discovery. Nothing here reads the ORM: the
model passes the host, the access token and the fraud-prevention headers in, so this is
testable against a mocked transport. Shapes and error codes are HMRC's published OpenAPI
specification (developer.service.hmrc.gov.uk, VAT (MTD) API 1.0).
"""

import asyncio
from urllib.parse import quote

# outbound: the transport only — built with the host from api_base_url (refuses a Live connection in a copy); token renewal is guarded separately.
import httpx

HMRC_API_SANDBOX = "https://test-api.service.hmrc.gov.uk"
HMRC_API_PRODUCTION = "https://api.service.hmrc.gov.uk"
ACCEPT = "application/vnd.hmrc.1.0+json"


class HmrcError(Exception):
    """An HMRC refusal, carrying its `code` (e.g. DUPLICATE_SUBMISSION) and, for a
    validation failure, the per-field `errors` HMRC lists."""

    def __init__(self, message, *, status_code=None, code=None, errors=None, correlation_id=None):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.errors = errors or []
        self.correlation_id = correlation_id

    def has_code(self, code):
        """Whether HMRC gave `code` — at the top, or (as a business rule refusal does, under
        BUSINESS_ERROR) in the list of errors beneath it."""
        return self.code == code or any((e or {}).get("code") == code for e in self.errors)


class HmrcClient:
    _MAX_RETRIES = 3
    _BACKOFF_S = 1.0
    _TIMEOUT_S = 30.0

    def __init__(self, api_host, access_token, fraud_headers, *, transport=None):
        self.api_host = api_host.rstrip("/")
        self.access_token = access_token
        self.fraud_headers = fraud_headers
        self._transport = transport

    async def _request(self, method, path, *, params=None, json=None):
        headers = {"Accept": ACCEPT, "Authorization": f"Bearer {self.access_token}", **self.fraud_headers}
        last = None
        for attempt in range(self._MAX_RETRIES):
            try:
                async with httpx.AsyncClient(timeout=self._TIMEOUT_S, transport=self._transport) as client:
                    response = await client.request(method, self.api_host + path, params=params, json=json,
                                                    headers=headers)
            except httpx.RequestError as exc:
                last = HmrcError(f"HMRC could not be reached: {exc}")
                await asyncio.sleep(self._BACKOFF_S * 2 ** attempt)
                continue
            # 429 (three requests a second per application) and 5xx are transient. A submission
            # is safe to repeat: HMRC refuses a second one for the period as DUPLICATE_SUBMISSION.
            if response.status_code == 429 or response.status_code >= 500:
                last = self._error(response)
                await asyncio.sleep(self._BACKOFF_S * 2 ** attempt)
                continue
            if response.status_code >= 400:
                raise self._error(response)
            return response
        raise last or HmrcError("HMRC did not answer.")

    @staticmethod
    def _error(response):
        try:
            body = response.json()
        except ValueError:
            body = {}
        return HmrcError(
            body.get("message") or f"HMRC answered {response.status_code}",
            status_code=response.status_code,
            code=body.get("code"),
            errors=body.get("errors"),
            correlation_id=response.headers.get("X-CorrelationId"),
        )

    async def obligations(self, vrn, *, status=None, date_from=None, date_to=None):
        params = {}
        if status:
            params["status"] = status
        if date_from:
            params["from"] = date_from.isoformat()
        if date_to:
            params["to"] = date_to.isoformat()
        response = await self._request("GET", f"/organisations/vat/{vrn}/obligations", params=params)
        return response.json().get("obligations", [])

    async def submit_return(self, vrn, body):
        """→ (receipt body, receipt headers): processingDate, formBundleNumber,
        paymentIndicator, chargeRefNumber; Receipt-ID, Receipt-Timestamp, X-CorrelationId."""
        response = await self._request("POST", f"/organisations/vat/{vrn}/returns", json=body)
        headers = {name: response.headers.get(name) for name in ("Receipt-ID", "Receipt-Timestamp", "X-CorrelationId")}
        return response.json(), headers

    async def view_return(self, vrn, period_key):
        response = await self._request("GET", f"/organisations/vat/{vrn}/returns/{quote(period_key, safe='')}")
        return response.json()

    async def liabilities(self, vrn, date_from, date_to):
        try:
            response = await self._request("GET", f"/organisations/vat/{vrn}/liabilities",
                                           params={"from": date_from.isoformat(), "to": date_to.isoformat()})
        except HmrcError as exc:
            if exc.status_code == 404:          # none in the range
                return []
            raise
        return response.json().get("liabilities", [])

    async def payments(self, vrn, date_from, date_to):
        try:
            response = await self._request("GET", f"/organisations/vat/{vrn}/payments",
                                           params={"from": date_from.isoformat(), "to": date_to.isoformat()})
        except HmrcError as exc:
            if exc.status_code == 404:
                return []
            raise
        return response.json().get("payments", [])
