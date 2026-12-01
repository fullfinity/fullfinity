# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Tests for the UPS provider (UpsIntegration).

Network-free: `_ups_request` is mocked (bypassing OAuth), asserting the
request-to-response mapping of each hook and cooperative super-delegation.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module shipping_ups
"""

from unittest.mock import patch

from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.testing import TestCase


SHIPMENT = {
    "ship_from": {"name": "WH", "street": "1 Depot Rd", "city": "Atlanta", "state": "GA", "zip": "30301", "country_code": "US", "phone": "1"},
    "ship_to": {"name": "Jane", "street": "5 High St", "city": "Austin", "state": "TX", "zip": "73301", "country_code": "US", "phone": "2"},
    "packages": [{"weight": 3.0, "length": 20, "width": 15, "height": 10, "value": 100.0}],
    "total_value": 100.0,
    "currency": "USD",
    "reference": "DEL-0003",
}


class UpsTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        Integration = get_model("Integration")
        Module = get_model("Module")
        cls.module = await Module.filter(identifier="shipping_ups").first()
        assert cls.module is not None, "shipping_ups must be installed for these tests"
        cls.integration = await Integration.create(
            name="UPS Test", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"), module=cls.module.id,
        )
        await cls.integration.update(
            ups_client_id="cid", ups_client_secret="secret", ups_account_number="A1B2C3",
        )

    async def integ(self):
        Integration = get_model("Integration")
        return await Integration.filter(id=self.integration.id).prefetch_related("module").first()


class TestUpsLifecycle(UpsTestBase):
    async def test_enable_requires_credentials(self):
        Integration = get_model("Integration")
        bare = await Integration.create(name="UPS Bare", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"), module=self.module.id)
        bare = await Integration.filter(id=bare.id).prefetch_related("module").first()
        with self.assertRaises(UserError):
            await bare.enable_integration()

    async def test_capabilities(self):
        integration = await self.integ()
        self.assertTrue(await integration.supports_shipping())
        self.assertTrue(await integration.supports_address_validation())


class TestUpsHooks(UpsTestBase):
    async def test_get_rates_mapping(self):
        integration = await self.integ()

        async def fake(self, method, path, **kwargs):
            assert path == "/api/rating/v2409/Shop"
            return {"RateResponse": {"RatedShipment": [
                {"Service": {"Code": "03"}, "TotalCharges": {"MonetaryValue": "12.34", "CurrencyCode": "USD"},
                 "GuaranteedDelivery": {"BusinessDaysInTransit": "3"}},
                {"Service": {"Code": "02"}, "TotalCharges": {"MonetaryValue": "22.00", "CurrencyCode": "USD"}}]}}

        with patch.object(get_model("Integration"), "_ups_request", fake):
            rates = await integration.get_rates(SHIPMENT)
        self.assertEqual(len(rates), 2)
        ground = next(r for r in rates if r["service"] == "03")
        self.assertEqual(ground["price"], 12.34)
        self.assertEqual(ground["service_name"], "UPS Ground")
        self.assertEqual(ground["transit_days"], 3)

    async def test_create_label_mapping(self):
        integration = await self.integ()

        async def fake(self, method, path, **kwargs):
            assert path == "/api/shipments/v2409/ship"
            return {"ShipmentResponse": {"ShipmentResults": {
                "ShipmentIdentificationNumber": "1Z999",
                "PackageResults": [{"TrackingNumber": "1Z9990001", "ShippingLabel": {"GraphicImage": "QkFTRTY0"}}],
                "ShipmentCharges": {"TotalCharges": {"MonetaryValue": "12.34", "CurrencyCode": "USD"}}}}}

        with patch.object(get_model("Integration"), "_ups_request", fake):
            result = await integration.create_label(SHIPMENT, "03")
        self.assertEqual(result["tracking_number"], "1Z9990001")
        self.assertEqual(result["carrier_shipment_id"], "1Z999")
        self.assertEqual(result["label_data"], "QkFTRTY0")
        self.assertEqual(result["cost"], 12.34)

    async def test_track_mapping(self):
        integration = await self.integ()

        async def fake(self, method, path, **kwargs):
            return {"trackResponse": {"shipment": [{"package": [{
                "activity": [{"status": {"description": "Delivered"}, "date": "20260720", "time": "100000",
                              "location": {"address": {"city": "Austin"}}}],
                "deliveryDate": [{"date": "20260720"}]}]}]}}

        with patch.object(get_model("Integration"), "_ups_request", fake):
            result = await integration.track_shipment("1Z9990001")
        self.assertEqual(result["status"], "Delivered")
        self.assertEqual(result["estimated_delivery"], "20260720")

    async def test_cancel_mapping(self):
        integration = await self.integ()

        async def fake(self, method, path, **kwargs):
            return {"VoidShipmentResponse": {"SummaryResult": {"Status": {"Code": "1", "Description": "Voided"}}}}

        with patch.object(get_model("Integration"), "_ups_request", fake):
            result = await integration.cancel_shipment("1Z999")
        self.assertTrue(result["success"])

    async def test_validate_address_mapping(self):
        integration = await self.integ()

        async def fake(self, method, path, **kwargs):
            return {"XAVResponse": {"ValidAddressIndicator": "", "Candidate": [
                {"AddressKeyFormat": {"PoliticalDivision2": "Austin", "PoliticalDivision1": "TX",
                                      "PostcodePrimaryLow": "73301", "CountryCode": "US"}}]}}

        with patch.object(get_model("Integration"), "_ups_request", fake):
            result = await integration.validate_address(SHIPMENT["ship_to"])
        self.assertTrue(result["valid"])
        self.assertEqual(result["normalized"]["city"], "Austin")

    async def test_non_ups_integration_defers_to_super(self):
        Integration = get_model("Integration")
        other = await Integration.create(name="Other", integration_category="Shipping")
        other = await Integration.filter(id=other.id).prefetch_related("module").first()
        with self.assertRaises(NotImplementedError):
            await other.track_shipment("X")
