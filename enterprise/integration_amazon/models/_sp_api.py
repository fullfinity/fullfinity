# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Amazon Selling Partner API (SP-API) client.

A thin, async HTTP client over the SP-API. It is deliberately a plain helper (the
leading underscore keeps it out of model discovery — see the module loader rules):
the `AmazonIntegration` model owns credentials and orchestration; this owns the wire
protocol only.

Auth is LWA (Login with Amazon) bearer-token only. Amazon retired the AWS SigV4 / IAM
signing requirement for SP-API, so a self-hosted seller needs nothing beyond their LWA
application (client id/secret) and a long-lived refresh token — no AWS account. The
refresh token is exchanged for a short-lived (~1h) access token, which we cache so we
don't re-mint one on every call.

Nothing here reads the ORM or env directly; the caller passes a `token_cache` (the
module hands it `env.valstore("integration_amazon")`) so the access token is shared
across workers and this class stays unit-testable with a dict.
"""

import asyncio
import logging
import time

# outbound: the transport only — built solely by AmazonIntegration._get_client, which refuses in a copy.
import httpx
from fullfinity.engine.utils import round_float

logger = logging.getLogger(__name__)

# LWA token exchange is the same host for every region.
LWA_TOKEN_URL = "https://api.amazon.com/auth/o2/token"

# SP-API is partitioned into three regional endpoints; a seller's marketplace lives in
# exactly one. The Selection stored on the integration uses these readable labels.
REGION_ENDPOINTS = {
    "North America": "https://sellingpartnerapi-na.amazon.com",
    "Europe": "https://sellingpartnerapi-eu.amazon.com",
    "Far East": "https://sellingpartnerapi-fe.amazon.com",
}

# The common marketplace ids, keyed by the readable marketplace name shown in the
# picker. Amazon identifies a marketplace by this opaque id on every call.
MARKETPLACE_IDS = {
    "Amazon.com — United States": "ATVPDKIKX0DER",
    "Amazon.ca — Canada": "A2EUQ1WTGCTBG2",
    "Amazon.com.mx — Mexico": "A1AM78C64UM0Y8",
    "Amazon.co.uk — United Kingdom": "A1F83G8C2ARO7P",
    "Amazon.de — Germany": "A1PA6795UKMFR9",
    "Amazon.fr — France": "A13V1IB3VIYZZH",
    "Amazon.it — Italy": "APJ6JRA9NG5V4",
    "Amazon.es — Spain": "A1RKKUPIHCS9HS",
    "Amazon.nl — Netherlands": "A1805IZSGTT6HS",
    "Amazon.com.au — Australia": "A39IBJ37TRP1C6",
    "Amazon.co.jp — Japan": "A1VC38T7YXB528",
    "Amazon.ae — United Arab Emirates": "A2VIGQ35RCS4UG",
    "Amazon.in — India": "A21TJRUUN4KGV",
}

# Which regional endpoint a marketplace name belongs to, so the seller only picks a
# marketplace and the region follows. (A seller with the same LWA app across regions
# still keeps one integration record per region — credentials are region-scoped.)
_MARKETPLACE_REGION = {
    "Amazon.com — United States": "North America",
    "Amazon.ca — Canada": "North America",
    "Amazon.com.mx — Mexico": "North America",
    "Amazon.com.au — Australia": "Far East",
    "Amazon.co.jp — Japan": "Far East",
    "Amazon.in — India": "Europe",
    "Amazon.ae — United Arab Emirates": "Europe",
}


def region_for_marketplace(marketplace_name: str) -> str:
    """The SP-API region a marketplace name belongs to. Defaults to Europe, which is
    the endpoint for every EU + Middle East/India marketplace not listed as NA/FE."""
    return _MARKETPLACE_REGION.get(marketplace_name, "Europe")


class AmazonSPAPIError(Exception):
    """A non-retryable SP-API failure. Carries Amazon's own error payload so the
    caller can surface the real reason (a rejected listing, a bad identifier) to the
    user verbatim rather than a generic 'sync failed'."""

    def __init__(self, message, *, status_code=None, errors=None):
        super().__init__(message)
        self.status_code = status_code
        self.errors = errors or []

    @property
    def amazon_reason(self) -> str:
        """The first human-readable reason Amazon gave, for display in the UI."""
        for err in self.errors:
            msg = err.get("message") or err.get("details")
            if msg:
                return msg
        return str(self)


class SPAPIClient:
    """Async SP-API client scoped to one seller + one marketplace.

    Construct per (company, marketplace); it is cheap. All calls raise
    `AmazonSPAPIError` on a terminal failure and transparently retry throttled (429)
    and transient 5xx responses with exponential backoff.
    """

    # SP-API rate limits are low and per-operation; 429s are expected under load, so
    # back off and retry rather than failing the whole sync on one throttle.
    _MAX_RETRIES = 4
    _BACKOFF_BASE_S = 1.0
    _TIMEOUT_S = 40.0

    def __init__(
        self,
        *,
        client_id,
        client_secret,
        refresh_token,
        marketplace_id,
        seller_id,
        region=None,
        marketplace_name=None,
        token_cache=None,
    ):
        self.client_id = client_id
        self.client_secret = client_secret
        self.refresh_token = refresh_token
        self.marketplace_id = marketplace_id
        self.seller_id = seller_id
        self.region = region or (region_for_marketplace(marketplace_name) if marketplace_name else "North America")
        self.endpoint = REGION_ENDPOINTS[self.region]
        # A key/value cache shared across workers (env.valstore) OR a plain dict in
        # tests. Access tokens are cached here keyed by the refresh token so a fleet of
        # workers mints one token, not one each.
        self._token_cache = token_cache if token_cache is not None else {}

    # --- auth -------------------------------------------------------------------

    def _token_cache_key(self) -> str:
        # Namespace by the refresh token's tail so two integrations (different sellers)
        # sharing one valstore never read each other's access token.
        return f"lwa_access_token:{self.refresh_token[-12:]}"

    async def _cache_get(self, key):
        getter = self._token_cache.get
        result = getter(key)
        if asyncio.iscoroutine(result):
            result = await result
        return result

    async def _cache_set(self, key, value, ttl=None):
        if isinstance(self._token_cache, dict):
            # plain dict (tests)
            self._token_cache[key] = value
            return
        await self._token_cache.set(key, value, ttl=ttl)

    async def access_token(self) -> str:
        """A valid LWA access token — cached until shortly before it expires, else
        refreshed. Raises `AmazonSPAPIError` if the refresh is rejected (bad/expired
        refresh token or LWA app), which is exactly the 'reconnect Amazon' case."""
        key = self._token_cache_key()
        cached = await self._cache_get(key)
        if cached and cached.get("expires_at", 0) > time.time() + 60:
            return cached["access_token"]

        async with httpx.AsyncClient(timeout=self._TIMEOUT_S) as client:
            resp = await client.post(
                LWA_TOKEN_URL,
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": self.refresh_token,
                    "client_id": self.client_id,
                    "client_secret": self.client_secret,
                },
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
        if resp.status_code != 200:
            raise AmazonSPAPIError(
                f"Amazon rejected the login (LWA {resp.status_code}). "
                "Reconnect the Amazon account in Integrations.",
                status_code=resp.status_code,
                errors=[{"message": _safe_json(resp).get("error_description") or resp.text}],
            )
        data = resp.json()
        token = data["access_token"]
        # LWA access tokens last 3600s; cache a touch under that.
        expires_in = int(data.get("expires_in", 3600))
        await self._cache_set(
            key,
            {"access_token": token, "expires_at": time.time() + expires_in},
            ttl=expires_in,
        )
        return token

    # --- transport --------------------------------------------------------------

    async def _request(self, method, path, *, params=None, json=None):
        """One SP-API call with auth + throttle/5xx backoff. Returns parsed JSON
        (or {} for an empty body). Raises `AmazonSPAPIError` on a terminal 4xx."""
        url = f"{self.endpoint}{path}"
        last_error = None
        for attempt in range(self._MAX_RETRIES):
            token = await self.access_token()
            headers = {
                "x-amz-access-token": token,
                "Content-Type": "application/json",
                "Accept": "application/json",
            }
            try:
                async with httpx.AsyncClient(timeout=self._TIMEOUT_S) as client:
                    resp = await client.request(method, url, params=params, json=json, headers=headers)
            except httpx.RequestError as exc:
                # Network blip — retry with backoff.
                last_error = AmazonSPAPIError(f"Amazon request failed: {exc}")
                await self._backoff(attempt)
                continue

            if resp.status_code == 429 or resp.status_code >= 500:
                # Throttled or Amazon-side transient — back off and retry.
                last_error = self._error_from_response(resp)
                await self._backoff(attempt, resp)
                continue

            if resp.status_code >= 400:
                # Terminal client error (bad listing, unknown order, unauthorized) —
                # surface Amazon's reason; the caller decides whether it's recoverable.
                raise self._error_from_response(resp)

            return resp.json() if resp.content else {}

        # Exhausted retries on throttle/transient failures.
        raise last_error or AmazonSPAPIError("Amazon request failed after retries")

    async def _backoff(self, attempt, resp=None):
        # SP-API does NOT send a Retry-After (nor a usable rate-limit header on a 429),
        # so throttle recovery is pure exponential backoff. The Retry-After check is kept
        # only as harmless defensiveness in case a fronting proxy adds one.
        delay = self._BACKOFF_BASE_S * (2 ** attempt)
        if resp is not None:
            retry_after = resp.headers.get("Retry-After")
            if retry_after:
                try:
                    delay = max(delay, float(retry_after))
                except ValueError:
                    pass
        await asyncio.sleep(delay)

    @staticmethod
    def _error_from_response(resp) -> "AmazonSPAPIError":
        body = _safe_json(resp)
        errors = body.get("errors") or []
        return AmazonSPAPIError(
            f"Amazon SP-API error {resp.status_code}",
            status_code=resp.status_code,
            errors=errors or [{"message": resp.text[:500]}],
        )

    # --- Orders (v2026-01-01) -------------------------------------------------------
    # Orders v0 (getOrders/getOrderItems/getOrderAddress) is deprecated and is removed on
    # 2027-03-27; v2026-01-01 returns items, buyer, recipient and proceeds on the order itself
    # and needs no Restricted Data Token — PII fields are returned or withheld by the roles
    # the application holds.

    _ORDER_DATA = "BUYER,RECIPIENT,PROCEEDS,FULFILLMENT,TAX"

    async def search_orders(self, *, last_updated_after=None, created_after=None, pagination_token=None):
        """A page of orders created or updated in the window. Use `last_updated_after` as the
        incremental cursor so status changes (shipped, cancelled) are re-pulled. Returns the
        raw payload: `orders`, `pagination.nextToken`, and `lastUpdatedBefore` (the cut-off
        Amazon applied, which is the next cursor)."""
        params = {"marketplaceIds": self.marketplace_id, "includedData": self._ORDER_DATA, "maxResultsPerPage": 100}
        if last_updated_after:
            params["lastUpdatedAfter"] = last_updated_after
        elif created_after:
            params["createdAfter"] = created_after
        if pagination_token:
            # Every other parameter must repeat the first request's, which the caller does.
            params["paginationToken"] = pagination_token
        return await self._request("GET", "/orders/2026-01-01/orders", params=params)

    async def get_order(self, amazon_order_id):
        """One order with its items (always included), buyer, recipient and proceeds."""
        data = await self._request(
            "GET", f"/orders/2026-01-01/orders/{_esc(amazon_order_id)}", params={"includedData": self._ORDER_DATA}
        )
        return data.get("order") or {}

    # --- Catalog (for importing existing Amazon listings) -----------------------

    async def search_catalog_items(self, *, identifiers=None, identifiers_type=None, keywords=None, page_token=None):
        """Search the Amazon catalog by identifier (ASIN/UPC/EAN/GTIN) or keywords.
        Used to resolve a local product to an existing ASIN, and to import listings."""
        params = {"marketplaceIds": self.marketplace_id, "includedData": "identifiers,summaries,attributes"}
        if page_token:
            params["pageToken"] = page_token
        if identifiers:
            params["identifiers"] = ",".join(identifiers)
            params["identifiersType"] = identifiers_type or "ASIN"
        if keywords:
            params["keywords"] = keywords
        return await self._request("GET", "/catalog/2022-04-01/items", params=params)

    # --- Listings (publish + inventory/price sync) ------------------------------

    async def get_listings_item(self, sku, *, included_data="summaries,attributes,issues,offers,fulfillmentAvailability"):
        """The seller's own listing for a SKU (its ASIN, status, issues, offers, and
        FBM fulfillment availability). Returns {} when the SKU isn't listed yet."""
        params = {"marketplaceIds": self.marketplace_id, "includedData": included_data}
        try:
            return await self._request(
                "GET", f"/listings/2021-08-01/items/{self.seller_id}/{_esc(sku)}", params=params
            )
        except AmazonSPAPIError as exc:
            if exc.status_code == 404:
                return {}
            raise

    async def put_listings_item(self, sku, *, product_type, attributes, requirements="LISTING"):
        """Create or fully replace a listing for `sku`. `attributes` is the product-type
        attribute map (price, condition, product identifier, fulfillment availability).
        Returns the submission result including status and any issues."""
        params = {"marketplaceIds": self.marketplace_id}
        body = {
            "productType": product_type,
            "requirements": requirements,
            "attributes": attributes,
        }
        return await self._request(
            "PUT", f"/listings/2021-08-01/items/{self.seller_id}/{_esc(sku)}", params=params, json=body
        )

    async def patch_listings_item(self, sku, *, product_type, patches):
        """JSON-Patch an existing listing (partial update) — used to push a new
        quantity or price without resubmitting the whole listing."""
        params = {"marketplaceIds": self.marketplace_id}
        body = {"productType": product_type, "patches": patches}
        return await self._request(
            "PATCH", f"/listings/2021-08-01/items/{self.seller_id}/{_esc(sku)}", params=params, json=body
        )

    async def set_fbm_quantity(self, sku, *, product_type, quantity):
        """Convenience: push an FBM (merchant-fulfilled) available quantity for a SKU
        by patching `fulfillment_availability`. FBA quantities are Amazon-managed and
        must not be pushed this way — the caller skips FBA listings."""
        patches = [
            {
                "op": "replace",
                "path": "/attributes/fulfillment_availability",
                "value": [{"fulfillment_channel_code": "DEFAULT", "quantity": int(max(0, quantity))}],
            }
        ]
        return await self.patch_listings_item(sku, product_type=product_type, patches=patches)

    async def set_price(self, sku, *, product_type, amount, currency):
        """Push a listing's price by patching `purchasable_offer`."""
        patches = [
            {
                "op": "replace",
                "path": "/attributes/purchasable_offer",
                "value": [
                    {
                        "marketplace_id": self.marketplace_id,
                        "currency": currency,
                        "our_price": [{"schedule": [{"value_with_tax": round_price(amount, currency)}]}],
                    }
                ],
            }
        ]
        return await self.patch_listings_item(sku, product_type=product_type, patches=patches)

    # --- FBA inventory (read-only; FBA stock is Amazon's) -----------------------

    async def get_fba_inventory(self, *, seller_skus=None, next_token=None):
        """FBA on-hand summaries. Read-only — used to show FBA availability, never to
        push (Amazon owns FBA stock)."""
        params = {"marketplaceIds": self.marketplace_id, "granularityType": "Marketplace",
                  "granularityId": self.marketplace_id, "details": "true"}
        if seller_skus:
            params["sellerSkus"] = ",".join(seller_skus[:50])
        if next_token:
            params["nextToken"] = next_token
        data = await self._request("GET", "/fba/inventory/v1/summaries", params=params)
        return data.get("payload", data)

    # --- Product type definitions (to resolve a productType for publishing) ------

    async def search_product_types(self, *, keywords=None):
        """Search the Product Type Definitions for this marketplace. A valid
        `productType` is required to publish; we resolve it from the product name/
        category, falling back to the generic `PRODUCT` type."""
        params = {"marketplaceIds": self.marketplace_id}
        if keywords:
            params["keywords"] = keywords
        return await self._request("GET", "/definitions/2020-09-01/productTypes", params=params)

    # --- Reports (enumerate the seller's existing listings) ---------------------

    # The SP-API has no "list all my listings" call; the supported way to enumerate a
    # seller's own listings is the Merchant Listings report. Requesting it is async:
    # create → poll until DONE → download the (optionally gzipped) tab-separated doc.
    _REPORT_POLL_INTERVAL_S = 5.0
    _REPORT_POLL_ATTEMPTS = 60  # ~5 minutes; large catalogues take a while to generate.

    async def create_report(self, report_type):
        data = await self._request(
            "POST",
            "/reports/2021-06-30/reports",
            json={"reportType": report_type, "marketplaceIds": [self.marketplace_id]},
        )
        return data.get("reportId")

    async def get_report(self, report_id):
        return await self._request("GET", f"/reports/2021-06-30/reports/{report_id}")

    async def get_report_document(self, document_id):
        return await self._request(
            "GET", f"/reports/2021-06-30/documents/{document_id}"
        )

    async def fetch_merchant_listings(self):
        """Request, await, download and parse the GET_MERCHANT_LISTINGS_ALL_DATA report.
        Returns a list of row dicts keyed by the report's column headers (seller-sku,
        asin1, item-name, price, quantity, fulfillment-channel, …). Returns [] if the
        report can't be produced (e.g. a brand-new seller with no listings)."""
        report_id = await self.create_report("GET_MERCHANT_LISTINGS_ALL_DATA")
        if not report_id:
            return []

        document_id = None
        for _ in range(self._REPORT_POLL_ATTEMPTS):
            report = await self.get_report(report_id)
            status = report.get("processingStatus")
            if status == "DONE":
                document_id = report.get("reportDocumentId")
                break
            if status in ("CANCELLED", "FATAL"):
                raise AmazonSPAPIError(
                    f"Amazon could not produce the listings report ({status}).",
                    errors=[{"message": f"Report {report_id} ended as {status}."}],
                )
            await asyncio.sleep(self._REPORT_POLL_INTERVAL_S)
        if not document_id:
            raise AmazonSPAPIError("Timed out waiting for the Amazon listings report.")

        doc = await self.get_report_document(document_id)
        text = await self._download_report_document(doc)
        return _parse_tsv(text)

    async def _download_report_document(self, doc) -> str:
        """Download a report document from its presigned URL (no auth header — the URL
        is pre-signed) and decode it, decompressing GZIP when Amazon compressed it."""
        import gzip

        url = doc.get("url")
        if not url:
            return ""
        async with httpx.AsyncClient(timeout=self._TIMEOUT_S) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            raw = resp.content
        if (doc.get("compressionAlgorithm") or "").upper() == "GZIP":
            raw = gzip.decompress(raw)
        # Merchant reports are commonly cp1252/latin-1; fall back rather than crash.
        for encoding in ("utf-8", "cp1252", "latin-1"):
            try:
                return raw.decode(encoding)
            except UnicodeDecodeError:
                continue
        return raw.decode("latin-1", errors="replace")


# Currencies a marketplace prices in whole units. Amazon.co.jp rejects a fractional JPY
# price, so a computed 999.5 must go out as 1000, not 999.5.
_ZERO_DECIMAL_CURRENCIES = frozenset({"JPY"})


def round_price(amount, currency) -> float:
    """A listing price rounded to the marketplace currency's minor unit."""
    digits = 0 if (currency or "").upper() in _ZERO_DECIMAL_CURRENCIES else 2
    # Half up (round_float): Python's round() takes a half to the EVEN neighbour, so 998.5
    # went out as 998 while 999.5 went out as 1000.
    value = round_float(float(amount), digits=digits)
    return int(value) if digits == 0 else value


def _esc(sku: str) -> str:
    """URL-encode a SKU for a path segment (SKUs may contain slashes/spaces)."""
    from urllib.parse import quote

    return quote(str(sku), safe="")


def _safe_json(resp) -> dict:
    try:
        return resp.json()
    except Exception:
        return {}


def _parse_tsv(text: str) -> list:
    """Parse an Amazon report's tab-separated body into a list of dicts keyed by the
    header row. Blank/short lines are skipped."""
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return []
    headers = [h.strip() for h in lines[0].split("\t")]
    rows = []
    for line in lines[1:]:
        cells = line.split("\t")
        if len(cells) < len(headers):
            cells += [""] * (len(headers) - len(cells))
        rows.append({headers[i]: cells[i].strip() for i in range(len(headers))})
    return rows
