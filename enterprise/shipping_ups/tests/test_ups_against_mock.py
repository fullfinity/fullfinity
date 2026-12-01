# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""UPS driven end to end over REAL HTTP, against a spec-shaped mock.

`test_ups_provider.py` patches `_ups_request` (bypassing OAuth). Here
`tests/carrier_mock.py` serves the UPS REST APIs' published shapes (Rating/Shipping/Void
v2409, Tracking v1, Address Validation v2 — github.com/UPS-API/api-documentation), checks
the Basic-auth token call, the Bearer + transId/transactionSrc headers and the elements
UPS requires (including units valid for the shipper's country), and the integration's
Sandbox URL points at it. Nothing here is patched.

Run with:
    ./fullfinity-server -c config.yaml test --module shipping_ups -k AgainstMock
"""

import base64
import importlib.util
import os
import threading

from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.testing import TestCase


def _load_mock():
    """`tests/` is not an importable package, so load the mock by path."""
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
    spec = importlib.util.spec_from_file_location(
        "carrier_mock", os.path.join(root, "tests", "carrier_mock.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


US_FROM = {"name": "Dock 4", "company": "Acme Inc", "street": "55 Glenlake Pkwy NE",
           "city": "Atlanta", "state": "GA", "zip": "30328", "country_code": "US",
           "phone": "4045550100"}
US_TO = {"name": "Jane Roe", "street": "5 High St", "city": "Austin", "state": "TX",
         "zip": "73301", "country_code": "US", "phone": "5125550100"}
GB_FROM = {"name": "Dock 1", "company": "Acme Ltd", "street": "1 Depot Rd", "city": "Leeds",
           "zip": "LS1 4AP", "country_code": "GB", "phone": "01135550100"}
GB_TO = {"name": "John Doe", "street": "10 Mill Ln", "city": "York", "zip": "YO1 7HH",
         "country_code": "GB", "phone": "01904550100"}


def _shipment(ship_from=US_FROM, ship_to=US_TO, packages=None):
    return {
        "ship_from": dict(ship_from),
        "ship_to": dict(ship_to),
        "packages": packages or [{"weight": 2.0, "length": 20, "width": 15, "height": 10, "value": 100.0}],
        "total_value": 100.0,
        "currency": "USD",
        "reference": "WH/OUT/0003",
    }


def _customs(lines=None, currency="USD", **overrides):
    """A customs block as `shipping_carrier` builds it from a delivery."""
    block = {
        "required": True, "currency": currency, "invoice_number": "S00042",
        "invoice_date": "2026-11-23", "incoterm": "DAP", "export_reason": "Sale",
        "lines": lines if lines is not None else [
            {"product": "Espresso Machine", "description": "Espresso Machine",
             "hs_code": "851671", "origin_country": "IT", "quantity": 2.0,
             "unit_value": 180.0, "weight": 9.5},
        ],
    }
    block.update(overrides)
    return block


class UpsAgainstMockTest(TestCase):
    """One mock per class, on an ephemeral port so parallel runs never collide."""

    @classmethod
    async def setUpClass(cls):
        cls.server = _load_mock().serve(port=0, quiet=True)
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

        Integration = get_model("Integration")
        cls.module = await get_model("Module").filter(identifier="shipping_ups").first()
        assert cls.module is not None, "shipping_ups must be installed for these tests"
        cls.integration = await Integration.create(
            name="UPS (mock)", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"), module=cls.module.id,
        )
        await cls.integration.update(
            integration_mode="Test", sandbox_url=cls.base_url,
            ups_client_id="mock-client", ups_client_secret="mock-secret",
            ups_account_number="A1B2C3",
        )

    @classmethod
    async def tearDownClass(cls):
        cls.server.shutdown()

    async def _integration(self):
        Integration = get_model("Integration")
        return await Integration.filter(id=self.integration.id).prefetch_related("module").first()

    async def test_the_sandbox_override_is_what_the_provider_calls(self):
        """If this fails, nothing else in this file is testing what it claims to."""
        integration = await self._integration()
        self.assertEqual((await integration._ups_base_url()), self.base_url)

    async def test_a_us_shipper_rates_in_pounds(self):
        """UPS refuses kilograms from a US shipper. The mock enforces the shipper-country
        rule, so a quote coming back at all proves the units; the price is the account's
        negotiated rate, not the published one."""
        integration = await self._integration()
        rates = await integration.get_rates(_shipment())
        ground = next(r for r in rates if r["service"] == "03")
        self.assertEqual((ground["price"], ground["currency"]), (15.10, "USD"))
        self.assertEqual(ground["transit_days"], 3)

    async def test_a_metric_shipper_rates_in_kilograms(self):
        integration = await self._integration()
        rates = await integration.get_rates(_shipment(GB_FROM, GB_TO))
        self.assertTrue(rates)

    async def test_a_label_round_trip(self):
        """The Shipping API names the box `Packaging` (Rating says `PackagingType`), needs
        `Request.RequestOption` and a `ShipmentCharge` list — all enforced by the mock."""
        integration = await self._integration()
        result = await integration.create_label(_shipment(), "03")
        self.assertTrue(result["tracking_number"].startswith("1Z"))
        self.assertEqual(result["label_format"], "GIF")
        self.assertTrue(base64.b64decode(result["label_data"]).startswith(b"GIF8"))
        self.assertEqual((result["cost"], result["currency"]), (15.10, "USD"))

    async def test_a_multi_box_shipment_gets_every_label(self):
        """UPS returns one GIF per box. All of them reach the single label a delivery
        stores, as a PDF with a page per box — taking the first left the rest unlabelled."""
        integration = await self._integration()
        boxes = [{"weight": 2.0, "length": 20, "width": 15, "height": 10, "value": 50.0},
                 {"weight": 3.0, "length": 30, "width": 20, "height": 15, "value": 50.0}]
        result = await integration.create_label(_shipment(packages=boxes), "03")
        self.assertEqual(result["label_format"], "PDF")
        pdf = base64.b64decode(result["label_data"])
        self.assertTrue(pdf.startswith(b"%PDF"))
        self.assertIn(b"/Count 2", pdf)

    async def test_void_round_trip(self):
        integration = await self._integration()
        result = await integration.cancel_shipment("1Z12345E0205271688")
        self.assertTrue(result["success"])

    async def test_a_refused_void_reads_as_a_message(self):
        """UPS nests its reason as `response.errors[]`; the shared reader did not reach it,
        so the user saw a status with no reason."""
        integration = await self._integration()
        result = await integration.cancel_shipment("1Z0000000000000000")
        self.assertFalse(result["success"])
        self.assertIn("Shipment Identification Number is invalid", result["message"])

    async def test_tracking_round_trip(self):
        integration = await self._integration()
        result = await integration.track_shipment("1Z12345E0205271688")
        self.assertEqual(result["status"], "On the Way")
        self.assertEqual(result["checkpoints"][0]["location"], "LOUISVILLE")
        self.assertEqual(result["estimated_delivery"], "20260811")

    async def test_address_validation_round_trip(self):
        integration = await self._integration()
        result = await integration.validate_address(US_TO)
        self.assertTrue(result["valid"])
        self.assertEqual(result["normalized"]["city"], "AUSTIN")

    async def test_address_validation_outside_its_coverage_says_so(self):
        """UPS validates US and Puerto Rico addresses only; elsewhere the answer is "not
        checked", never a failed request."""
        integration = await self._integration()
        result = await integration.validate_address(GB_TO)
        self.assertFalse(result["valid"])
        self.assertIn("United States", result["messages"][0])

    async def test_an_international_label_carries_its_declaration(self):
        """US -> CA: the commercial invoice form (HS code, origin, unit value per product,
        sold-to party) and the `InvoiceLineTotal` UPS requires on this lane — both enforced
        by the mock — and UPS's rendered invoice returned beside the label."""
        integration = await self._integration()
        canada = dict(US_TO, country_code="CA", city="Toronto", zip="M5V2T6", state="ON")
        shipment = dict(_shipment(ship_to=canada), customs=_customs())
        result = await integration.create_label(shipment, "11")
        self.assertTrue(result["tracking_number"])
        self.assertEqual([d["name"] for d in result["documents"]], ["commercial_invoice"])
        self.assertEqual(result["documents"][0]["format"], "PDF")

    async def test_a_line_without_hs_code_is_refused_by_name(self):
        integration = await self._integration()
        canada = dict(US_TO, country_code="CA", city="Toronto", zip="M5V2T6", state="ON")
        lines = [{"product": "Grinder", "description": "Grinder", "hs_code": "",
                  "origin_country": "DE", "quantity": 1.0, "unit_value": 80.0, "weight": 2.0}]
        with self.assertRaises(UserError) as caught:
            await integration.create_label(dict(_shipment(ship_to=canada), customs=_customs(lines)), "11")
        self.assertIn("no HS code on Grinder", str(caught.exception))
