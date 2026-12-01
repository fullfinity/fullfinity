# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Tests for the FedEx provider (FedexIntegration).

Network-free: `_fedex_request` is mocked (which also bypasses OAuth token
fetching), so these assert the request-to-response mapping of each hook and the
cooperative `_is_fedex` super-delegation.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module shipping_fedex
"""

from unittest.mock import patch

from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.testing import TestCase


SHIPMENT = {
    "ship_from": {"name": "WH", "street": "1 Depot Rd", "city": "Memphis", "state": "TN", "zip": "38116", "country_code": "US", "phone": "1"},
    "ship_to": {"name": "Jane", "street": "5 High St", "city": "Austin", "state": "TX", "zip": "73301", "country_code": "US", "phone": "2"},
    "packages": [{"weight": 3.0, "length": 20, "width": 15, "height": 10, "value": 100.0}],
    "total_value": 100.0,
    "currency": "USD",
    "reference": "DEL-0002",
}


class FedexTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        Integration = get_model("Integration")
        Module = get_model("Module")
        cls.module = await Module.filter(identifier="shipping_fedex").first()
        assert cls.module is not None, "shipping_fedex must be installed for these tests"
        cls.integration = await Integration.create(
            name="FedEx Test", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"), module=cls.module.id,
        )
        await cls.integration.update(
            fedex_client_id="cid", fedex_client_secret="secret", fedex_account_number="740561073",
        )

    async def integ(self):
        Integration = get_model("Integration")
        return await Integration.filter(id=self.integration.id).prefetch_related("module").first()


class TestFedexLifecycle(FedexTestBase):
    async def test_enable_requires_credentials(self):
        Integration = get_model("Integration")
        bare = await Integration.create(name="FedEx Bare", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"), module=self.module.id)
        bare = await Integration.filter(id=bare.id).prefetch_related("module").first()
        with self.assertRaises(UserError):
            await bare.enable_integration()

    async def test_capabilities(self):
        integration = await self.integ()
        self.assertTrue(await integration.supports_shipping())
        self.assertTrue(await integration.supports_address_validation())


class TestFedexHooks(FedexTestBase):
    async def test_get_rates_mapping(self):
        integration = await self.integ()

        async def fake(self, method, path, **kwargs):
            assert path == "/rate/v1/rates/quotes"
            return {"output": {"rateReplyDetails": [
                {"serviceType": "FEDEX_GROUND", "serviceName": "FedEx Ground",
                 "ratedShipmentDetails": [{"totalNetCharge": 18.75, "currency": "USD"}],
                 "commit": {"transitDays": {"description": "2 business days"}}}]}}

        with patch.object(get_model("Integration"), "_fedex_request", fake):
            rates = await integration.get_rates(SHIPMENT)
        self.assertEqual(rates[0]["service"], "FEDEX_GROUND")
        self.assertEqual(rates[0]["price"], 18.75)
        self.assertEqual(rates[0]["currency"], "USD")

    async def test_create_label_mapping(self):
        integration = await self.integ()

        async def fake(self, method, path, **kwargs):
            assert path == "/ship/v1/shipments"
            return {"output": {"transactionShipments": [{
                "pieceResponses": [{"trackingNumber": "794953551000",
                                    "packageDocuments": [{"encodedLabel": "QkFTRTY0"}]}],
                "completedShipmentDetail": {"shipmentRating": {"shipmentRateDetails": [
                    {"totalNetCharge": 18.75, "currency": "USD"}]}}}]}}

        with patch.object(get_model("Integration"), "_fedex_request", fake):
            result = await integration.create_label(SHIPMENT, "FEDEX_GROUND")
        self.assertEqual(result["tracking_number"], "794953551000")
        self.assertEqual(result["label_data"], "QkFTRTY0")
        self.assertEqual(result["cost"], 18.75)

    async def test_track_mapping(self):
        integration = await self.integ()

        async def fake(self, method, path, **kwargs):
            return {"output": {"completeTrackResults": [{"trackResults": [{
                "latestStatusDetail": {"description": "Delivered"},
                "scanEvents": [{"date": "2026-07-20T10:00:00", "eventDescription": "Delivered",
                                "scanLocation": {"city": "Austin"}}],
                "estimatedDeliveryTimeWindow": {"window": {"ends": "2026-07-20T12:00:00"}}}]}]}}

        with patch.object(get_model("Integration"), "_fedex_request", fake):
            result = await integration.track_shipment("794953551000")
        self.assertEqual(result["status"], "Delivered")
        self.assertEqual(result["checkpoints"][0]["location"], "Austin")
        self.assertEqual(result["estimated_delivery"], "2026-07-20T12:00:00")

    async def test_cancel_mapping(self):
        integration = await self.integ()

        async def fake(self, method, path, **kwargs):
            assert path == "/ship/v1/shipments/cancel"
            return {"output": {"cancelledShipment": True}}

        with patch.object(get_model("Integration"), "_fedex_request", fake):
            result = await integration.cancel_shipment("794953551000")
        self.assertTrue(result["success"])

    async def test_non_fedex_integration_defers_to_super(self):
        Integration = get_model("Integration")
        other = await Integration.create(name="Other", integration_category="Shipping")
        other = await Integration.filter(id=other.id).prefetch_related("module").first()
        with self.assertRaises(NotImplementedError):
            await other.create_label(SHIPMENT, "X")
