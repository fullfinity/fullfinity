# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Tests for the DHL Express provider (DhlIntegration).

Network-free: the HTTP layer (`_dhl_request`) is mocked, so these assert the
request-to-response mapping of each carrier hook and the cooperative `_is_dhl`
super-delegation.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module shipping_dhl
"""

from unittest.mock import patch

from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.testing import TestCase


SHIPMENT = {
    "ship_from": {"name": "WH", "street": "1 Depot Rd", "city": "Berlin", "zip": "10115", "country_code": "DE", "phone": "123"},
    "ship_to": {"name": "Jane", "street": "5 High St", "city": "Munich", "zip": "80331", "country_code": "DE", "phone": "456"},
    "packages": [{"weight": 2.5, "length": 20, "width": 15, "height": 10, "value": 100.0}],
    "total_value": 100.0,
    "currency": "EUR",
    "reference": "DEL-0001",
}


class DhlTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        Integration = get_model("Integration")
        Module = get_model("Module")
        cls.module = await Module.filter(identifier="shipping_dhl").first()
        assert cls.module is not None, "shipping_dhl must be installed for these tests"
        cls.integration = await Integration.create(
            name="DHL Test", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"), module=cls.module.id,
        )
        await cls.integration.update(
            dhl_api_key="key", dhl_api_secret="secret", dhl_account_number="123456789",
        )

    async def integ(self):
        Integration = get_model("Integration")
        return await Integration.filter(id=self.integration.id).prefetch_related("module").first()


class TestDhlLifecycle(DhlTestBase):
    async def test_enable_requires_credentials(self):
        Integration = get_model("Integration")
        bare = await Integration.create(name="DHL Bare", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"), module=self.module.id)
        bare = await Integration.filter(id=bare.id).prefetch_related("module").first()
        with self.assertRaises(UserError):
            await bare.enable_integration()

    async def test_capabilities(self):
        integration = await self.integ()
        self.assertTrue(await integration.supports_shipping())
        self.assertTrue(await integration.supports_address_validation())
        services = await integration.carrier_services()
        self.assertTrue(any(s["code"] == "P" for s in services))

    async def test_install_auto_registers_integration(self):
        # Installing the module (via the integrations framework) auto-creates a
        # shared Integration record from the manifest — category + image + module.
        Integration = get_model("Integration")
        auto = await Integration.filter(identifier="shipping_dhl").prefetch_related("module").first()
        self.assertIsNotNone(auto, "install should auto-register the DHL Integration")
        self.assertEqual(auto.integration_category, "Shipping")
        self.assertTrue(auto.image, "the manifest image should be stored on the Integration")
        self.assertEqual(auto.module.identifier, "shipping_dhl")


class TestDhlHooks(DhlTestBase):
    async def test_get_rates_mapping(self):
        integration = await self.integ()

        async def fake(self, method, path, **kwargs):
            assert path == "/rates"
            return {"products": [{"productCode": "P", "productName": "DHL Express Worldwide",
                                  "totalPrice": [{"price": 25.5, "priceCurrency": "EUR"}],
                                  "deliveryCapabilities": {"totalTransitDays": 2}}]}

        with patch.object(get_model("Integration"), "_dhl_request", fake):
            rates = await integration.get_rates(SHIPMENT)
        self.assertEqual(len(rates), 1)
        self.assertEqual(rates[0]["service"], "P")
        self.assertEqual(rates[0]["price"], 25.5)
        self.assertEqual(rates[0]["currency"], "EUR")
        self.assertEqual(rates[0]["transit_days"], 2)

    async def test_create_label_mapping(self):
        integration = await self.integ()

        async def fake(self, method, path, **kwargs):
            assert path == "/shipments"
            # DHL documents this list as "invoice, proforma, label or receipt", in no
            # promised order — so the label is deliberately NOT first here.
            return {"shipmentTrackingNumber": "1234567890",
                    "documents": [
                        {"imageFormat": "PDF", "content": "UkVDRUlQVA==", "typeCode": "receipt"},
                        {"imageFormat": "PDF", "content": "QkFTRTY0", "typeCode": "label"},
                    ],
                    "shipmentCharges": [{"price": 30.0, "priceCurrency": "EUR"}]}

        with patch.object(get_model("Integration"), "_dhl_request", fake):
            result = await integration.create_label(SHIPMENT, "P")
        self.assertEqual(result["tracking_number"], "1234567890")
        self.assertEqual(result["label_data"], "QkFTRTY0")
        self.assertEqual(result["label_format"], "PDF")
        self.assertEqual(result["cost"], 30.0)
        self.assertIn("1234567890", result["tracking_url"])

    async def test_track_mapping(self):
        integration = await self.integ()

        # The event shape is the spec's (dpdhl-express-api 3.3.1): `date` and `time` are
        # separate fields and the place is a `serviceArea` list. There is no `timestamp`
        # and no `location.address` on this response.
        async def fake(self, method, path, **kwargs):
            return {"shipments": [{"status": "Success", "estimatedDeliveryDate": "2026-07-20",
                                   "events": [{"date": "2026-07-20",
                                               "time": "10:00:00",
                                               "typeCode": "OK",
                                               "description": "Delivered",
                                               "serviceArea": [{"code": "MUC", "description": "Munich - Germany"}]}]}]}

        with patch.object(get_model("Integration"), "_dhl_request", fake):
            result = await integration.track_shipment("1234567890")
        # The parcel's state is its latest event — `shipments[].status` is the lookup's.
        self.assertEqual(result["status"], "Delivered")
        self.assertEqual(result["estimated_delivery"], "2026-07-20")
        checkpoint = result["checkpoints"][0]
        self.assertEqual(checkpoint["timestamp"], "2026-07-20 10:00:00")
        self.assertEqual(checkpoint["location"], "Munich - Germany")
        self.assertEqual(checkpoint["description"], "Delivered")

    async def test_validate_address_mapping(self):
        integration = await self.integ()

        async def fake(self, method, path, **kwargs):
            return {"address": [{"cityName": "Munich", "postalCode": "80331", "countryCode": "DE"}]}

        with patch.object(get_model("Integration"), "_dhl_request", fake):
            result = await integration.validate_address(SHIPMENT["ship_to"])
        self.assertTrue(result["valid"])
        self.assertEqual(result["normalized"]["city"], "Munich")

    async def test_cancel_reports_unsupported(self):
        # DHL Express has no API to void a shipment/label — the hook says so honestly.
        integration = await self.integ()
        result = await integration.cancel_shipment("1234567890")
        self.assertFalse(result["success"])
        self.assertIn("does not support", result["message"].lower())

    async def test_non_dhl_integration_defers_to_super(self):
        # An Integration with no backing DHL module must not run DHL logic.
        Integration = get_model("Integration")
        other = await Integration.create(name="Other", integration_category="Shipping")
        other = await Integration.filter(id=other.id).prefetch_related("module").first()
        with self.assertRaises(NotImplementedError):
            await other.get_rates(SHIPMENT)
