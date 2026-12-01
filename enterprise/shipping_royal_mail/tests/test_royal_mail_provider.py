# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Tests for the Royal Mail provider (RoyalMailIntegration).

Network-free: `_rm_request` is mocked for the endpoints RM exposes. Rating uses a
built-in weight-band estimate (RM has no live-quote endpoint), so get_rates needs
no mock. Royal Mail offers no address validation, so that probe stays False.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module shipping_royal_mail
"""

from unittest.mock import patch

from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.testing import TestCase


SHIPMENT = {
    "ship_from": {"name": "WH", "street": "1 Depot Rd", "city": "London", "zip": "EC1A 1BB", "country_code": "GB", "phone": "1"},
    "ship_to": {"name": "Jane", "street": "5 High St", "city": "Leeds", "zip": "LS1 1AA", "country_code": "GB", "phone": "2"},
    "packages": [{"weight": 1.2, "length": 20, "width": 15, "height": 10, "value": 40.0}],
    "total_value": 40.0,
    "currency": "GBP",
    "reference": "DEL-0004",
}


class RmTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        Integration = get_model("Integration")
        Module = get_model("Module")
        cls.module = await Module.filter(identifier="shipping_royal_mail").first()
        assert cls.module is not None, "shipping_royal_mail must be installed for these tests"
        cls.integration = await Integration.create(
            name="Royal Mail Test", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"), module=cls.module.id,
        )
        await cls.integration.update(
            royalmail_api_key="cnd_key", royalmail_client_id="cid", royalmail_client_secret="secret",
        )

    async def integ(self):
        Integration = get_model("Integration")
        return await Integration.filter(id=self.integration.id).prefetch_related("module").first()


class TestRmLifecycle(RmTestBase):
    async def test_enable_requires_credentials(self):
        Integration = get_model("Integration")
        bare = await Integration.create(name="RM Bare", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"), module=self.module.id)
        bare = await Integration.filter(id=bare.id).prefetch_related("module").first()
        with self.assertRaises(UserError):
            await bare.enable_integration()

    async def test_capabilities(self):
        integration = await self.integ()
        self.assertTrue(await integration.supports_shipping())
        # Royal Mail has no address-validation endpoint on this API.
        self.assertFalse(await integration.supports_address_validation())


class TestRmHooks(RmTestBase):
    async def test_get_rates_estimate(self):
        integration = await self.integ()
        rates = await integration.get_rates(SHIPMENT)
        self.assertTrue(rates)
        tracked48 = next(r for r in rates if r["service"] == "TPS")
        # 1.2 kg falls in the first (<=2 kg) band for Tracked 48.
        self.assertEqual(tracked48["price"], 3.29)
        self.assertEqual(tracked48["currency"], "GBP")

    async def test_create_label_mapping(self):
        # Create/label goes through the Click & Drop API (POST /orders).
        integration = await self.integ()

        async def fake(self, method, path, **kwargs):
            assert path == "/orders" and method == "POST"
            body = kwargs["json"]
            assert body["items"][0]["packages"][0]["weightInGrams"] == 1200
            return {"successCount": 1, "createdOrders": [
                {"orderIdentifier": 987654, "trackingNumber": "AB123456789GB", "label": "QkFTRTY0"}]}

        with patch.object(get_model("Integration"), "_cnd_request", fake):
            result = await integration.create_label(SHIPMENT, "TPS")
        self.assertEqual(result["tracking_number"], "AB123456789GB")
        self.assertEqual(result["carrier_shipment_id"], "987654")
        self.assertEqual(result["label_data"], "QkFTRTY0")

    async def test_track_mapping(self):
        # Tracking goes through the Tracking API v2 (GET /mailpieces/v2/{tn}/events).
        integration = await self.integ()

        # `estimatedDelivery` is a sibling of `summary` on the mail piece and is an
        # OBJECT (date + window), not a string inside the summary — Tracking API v2.
        async def fake(self, method, path, **kwargs):
            assert path.startswith("/mailpieces/v2/")
            return {"mailPieces": {
                "mailPieceId": "AB123456789GB",
                "summary": {"summaryLine": "Delivered", "statusDescription": "Delivered"},
                "estimatedDelivery": {"date": "2026-07-20T00:00:00+01:00",
                                      "startOfEstimatedWindow": "2026-07-20T08:00:00+01:00",
                                      "endOfEstimatedWindow": "2026-07-20T11:00:00+01:00"},
                "events": [{"eventCode": "EVNMI", "eventDateTime": "2026-07-20T10:00:00",
                            "eventName": "Delivered", "locationName": "Leeds DO"}]}}

        with patch.object(get_model("Integration"), "_tracking_request", fake):
            result = await integration.track_shipment("AB123456789GB")
        self.assertEqual(result["status"], "Delivered")
        self.assertEqual(result["checkpoints"][0]["location"], "Leeds DO")
        self.assertEqual(result["estimated_delivery"], "2026-07-20T00:00:00+01:00")

    async def test_a_failed_order_reports_the_carriers_message(self):
        """A failed order's errors are `{errorCode, errorMessage, fields}` (Click & Drop
        swagger v1) — the user must not be shown a stringified dict, nor nothing."""
        integration = await self.integ()

        async def fake(self, method, path, **kwargs):
            return {"successCount": 0, "errorsCount": 1, "createdOrders": [], "failedOrders": [
                {"order": {}, "errors": [{"errorCode": 12,
                                          "errorMessage": "Postcode is not valid for the destination.",
                                          "fields": [{"fieldName": "postcode", "value": ""}]}]}]}

        with patch.object(get_model("Integration"), "_cnd_request", fake):
            with self.assertRaises(UserError) as caught:
                await integration.create_label(SHIPMENT, "TPS")
        self.assertIn("Postcode is not valid", str(caught.exception))
        self.assertNotIn("{", str(caught.exception))

    async def test_cancel_mapping(self):
        # Cancel goes through the Click & Drop API (DELETE /orders/{id}).
        integration = await self.integ()

        async def fake(self, method, path, **kwargs):
            assert method == "DELETE" and path == "/orders/987654"
            return {"deletedOrders": [{"orderIdentifier": 987654}]}

        with patch.object(get_model("Integration"), "_cnd_request", fake):
            result = await integration.cancel_shipment("987654")
        self.assertTrue(result["success"])

    async def test_non_rm_integration_defers_to_super(self):
        Integration = get_model("Integration")
        other = await Integration.create(name="Other", integration_category="Shipping")
        other = await Integration.filter(id=other.id).prefetch_related("module").first()
        with self.assertRaises(NotImplementedError):
            await other.create_label(SHIPMENT, "X")
