# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""SP-API client tests — the network layer, fully mocked.

Covers the parts that must be right without a live Amazon account: LWA token caching
and refresh, throttle/transient retry with backoff, terminal-error surfacing (Amazon's
reason reaches the caller), the report TSV parser, and the region/marketplace maps.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module integration_amazon
"""

from unittest.mock import patch

from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.integration_amazon.models import _sp_api
from fullfinity.enterprise.integration_amazon.models._sp_api import (
    AmazonSPAPIError,
    SPAPIClient,
    region_for_marketplace,
    _parse_tsv,
)


class _FakeResp:
    def __init__(self, status_code=200, json_data=None, content=b"{}", headers=None, text=""):
        self.status_code = status_code
        self._json = json_data if json_data is not None else {}
        self.content = content
        self.headers = headers or {}
        self.text = text

    def json(self):
        return self._json


class _FakeAsyncClient:
    """Stands in for httpx.AsyncClient — an async context manager whose calls defer to
    a handler(method, url, kwargs) -> _FakeResp."""

    def __init__(self, handler):
        self._handler = handler

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, **kwargs):
        return self._handler("POST", url, kwargs)

    async def get(self, url, **kwargs):
        return self._handler("GET", url, kwargs)

    async def request(self, method, url, **kwargs):
        return self._handler(method, url, kwargs)


def _patch_http(handler):
    return patch.object(_sp_api.httpx, "AsyncClient", lambda *a, **k: _FakeAsyncClient(handler))


def _make_client(token_cache=None):
    return SPAPIClient(
        client_id="cid",
        client_secret="secret",
        refresh_token="Atzr|refresh-token-value",
        marketplace_id="ATVPDKIKX0DER",
        seller_id="SELLER1",
        marketplace_name="Amazon.com — United States",
        token_cache=token_cache if token_cache is not None else {},
    )


class TestLwaAuth(TestCase):
    async def test_token_is_cached_across_calls(self):
        calls = {"n": 0}

        def handler(method, url, kwargs):
            if url == _sp_api.LWA_TOKEN_URL:
                calls["n"] += 1
                return _FakeResp(json_data={"access_token": "AT1", "expires_in": 3600})
            return _FakeResp()

        client = _make_client()
        with _patch_http(handler):
            t1 = await client.access_token()
            t2 = await client.access_token()
        self.assertEqual(t1, "AT1")
        self.assertEqual(t2, "AT1")
        self.assertEqual(calls["n"], 1, "second call must hit the cache, not LWA")

    async def test_expired_token_is_refreshed(self):
        calls = {"n": 0}

        def handler(method, url, kwargs):
            calls["n"] += 1
            return _FakeResp(json_data={"access_token": f"AT{calls['n']}", "expires_in": 3600})

        # Seed the cache with an already-expired token.
        cache = {"lwa_access_token:refresh-token-value": {"access_token": "OLD", "expires_at": 0}}
        client = _make_client(token_cache=cache)
        with _patch_http(handler):
            token = await client.access_token()
        self.assertEqual(token, "AT1")
        self.assertEqual(calls["n"], 1)

    async def test_lwa_rejection_raises_reconnect_error(self):
        def handler(method, url, kwargs):
            return _FakeResp(status_code=400, json_data={"error_description": "invalid_grant"})

        client = _make_client()
        with _patch_http(handler):
            with self.assertRaises(AmazonSPAPIError):
                await client.access_token()


class TestRequestRetry(TestCase):
    async def test_throttle_then_success(self):
        seq = [_FakeResp(status_code=429, headers={}), _FakeResp(status_code=200, json_data={"ok": True})]
        steps = {"i": 0}

        def handler(method, url, kwargs):
            if url == _sp_api.LWA_TOKEN_URL:
                return _FakeResp(json_data={"access_token": "AT", "expires_in": 3600})
            resp = seq[min(steps["i"], len(seq) - 1)]
            steps["i"] += 1
            return resp

        client = _make_client()
        with _patch_http(handler), patch.object(_sp_api.asyncio, "sleep", self._noop):
            result = await client._request("GET", "/orders/v0/orders")
        self.assertEqual(result, {"ok": True})
        self.assertGreaterEqual(steps["i"], 2, "should have retried after the 429")

    async def test_terminal_error_surfaces_amazon_reason(self):
        def handler(method, url, kwargs):
            if url == _sp_api.LWA_TOKEN_URL:
                return _FakeResp(json_data={"access_token": "AT", "expires_in": 3600})
            return _FakeResp(
                status_code=400,
                json_data={"errors": [{"message": "Invalid SKU", "code": "4000001"}]},
            )

        client = _make_client()
        with _patch_http(handler):
            with self.assertRaises(AmazonSPAPIError) as ctx:
                await client._request("PUT", "/listings/2021-08-01/items/S/SKU")
        self.assertEqual(ctx.exception.amazon_reason, "Invalid SKU")

    @staticmethod
    async def _noop(*a, **k):
        return None


class TestHelpers(TestCase):
    async def test_region_for_marketplace(self):
        self.assertEqual(region_for_marketplace("Amazon.com — United States"), "North America")
        self.assertEqual(region_for_marketplace("Amazon.co.jp — Japan"), "Far East")
        self.assertEqual(region_for_marketplace("Amazon.de — Germany"), "Europe")
        # Unknown marketplace falls back to Europe (the widest endpoint).
        self.assertEqual(region_for_marketplace("Amazon.xx — Nowhere"), "Europe")

    async def test_parse_tsv(self):
        text = "seller-sku\tasin1\tquantity\nSKU1\tB00TEST\t7\nSKU2\tB00ABCD\t0\n"
        rows = _parse_tsv(text)
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["seller-sku"], "SKU1")
        self.assertEqual(rows[0]["asin1"], "B00TEST")
        self.assertEqual(rows[1]["quantity"], "0")

    async def test_parse_tsv_empty(self):
        self.assertEqual(_parse_tsv(""), [])
        self.assertEqual(_parse_tsv("only-a-header\n"), [])
