# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""FedEx driven end to end over REAL HTTP, against a spec-shaped mock.

`test_fedex_provider.py` patches `_fedex_request` (bypassing OAuth) and asserts the
mapping against dicts this repo wrote. Here `tests/carrier_mock.py` serves the FedEx REST
APIs' published shapes — the client-credentials token at /oauth/token, then Bearer on
Rate/Ship/Track/Address v1 — checks the fields FedEx requires, and the integration's
Sandbox URL points at it. Nothing here is patched.

Run with:
    ./fullfinity-server -c config.yaml test --module shipping_fedex -k AgainstMock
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


def _shipment(packages=None, ship_to_country="US", **ship_to):
    return {
        "ship_from": {"name": "Dock 4", "company": "Acme Inc", "street": "1 Depot Rd",
                      "city": "Memphis", "state": "TN", "zip": "38116", "country_code": "US",
                      "phone": "9015550100"},
        "ship_to": {"name": "Jane Roe", "street": "5 High St", "city": "Austin", "state": "TX",
                    "zip": "73301", "country_code": ship_to_country, "phone": "5125550100",
                    **ship_to},
        "packages": packages or [{"weight": 3.0, "length": 20.4, "width": 15, "height": 10, "value": 100.0}],
        "total_value": 100.0,
        "currency": "USD",
        "reference": "WH/OUT/0002",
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


class FedexAgainstMockTest(TestCase):
    """One mock per class, on an ephemeral port so parallel runs never collide."""

    @classmethod
    async def setUpClass(cls):
        cls.server = _load_mock().serve(port=0, quiet=True)
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

        Integration = get_model("Integration")
        cls.module = await get_model("Module").filter(identifier="shipping_fedex").first()
        assert cls.module is not None, "shipping_fedex must be installed for these tests"
        cls.integration = await Integration.create(
            name="FedEx (mock)", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"), module=cls.module.id,
        )
        await cls.integration.update(
            integration_mode="Test", sandbox_url=cls.base_url,
            fedex_client_id="mock-client", fedex_client_secret="mock-secret",
            fedex_account_number="740561073",
        )

    @classmethod
    async def tearDownClass(cls):
        cls.server.shutdown()

    async def _integration(self, integration=None):
        Integration = get_model("Integration")
        return await Integration.filter(id=(integration or self.integration).id).prefetch_related("module").first()

    async def test_the_sandbox_override_is_what_the_provider_calls(self):
        """If this fails, nothing else in this file is testing what it claims to."""
        integration = await self._integration()
        self.assertEqual((await integration._fedex_base_url()), self.base_url)

    async def test_rates_quote_the_account_rate(self):
        """FedEx returns the LIST (published) rate beside the ACCOUNT rate; the mock puts
        LIST first. The quote is what this account is billed."""
        integration = await self._integration()
        rates = await integration.get_rates(_shipment())
        ground = next(r for r in rates if r["service"] == "FEDEX_GROUND")
        self.assertEqual((ground["price"], ground["currency"]), (21.4, "USD"))
        self.assertEqual(ground["transit_days"], 3)

    async def test_a_label_round_trip(self):
        integration = await self._integration()
        result = await integration.create_label(_shipment(), "FEDEX_GROUND")
        self.assertTrue(result["tracking_number"].startswith("7"))
        self.assertTrue(base64.b64decode(result["label_data"]).startswith(b"%PDF"))
        self.assertEqual((result["cost"], result["currency"]), (21.4, "USD"))

    async def test_a_multi_box_shipment_gets_every_label(self):
        """Two boxes, two labels: they come back merged into ONE document, which is what
        the delivery stores. Taking the first piece's label left box two unlabelled."""
        integration = await self._integration()
        boxes = [{"weight": 2.0, "length": 20, "width": 15, "height": 10, "value": 50.0},
                 {"weight": 4.0, "length": 30, "width": 20, "height": 15, "value": 50.0}]
        result = await integration.create_label(_shipment(packages=boxes), "FEDEX_GROUND")
        self.assertIn(b"/Count 2", base64.b64decode(result["label_data"]))
        # The MASTER tracking number covers both boxes (and is what cancel takes) — the
        # mock suffixes each box's own number.
        self.assertEqual(len(result["tracking_number"]), 11)

    async def test_cancel_round_trip(self):
        integration = await self._integration()
        result = await integration.cancel_shipment("794953551000")
        self.assertTrue(result["success"])

    async def test_tracking_round_trip(self):
        integration = await self._integration()
        result = await integration.track_shipment("794953551000")
        self.assertEqual(result["status"], "In transit")
        self.assertEqual(result["checkpoints"][0]["location"], "MEMPHIS")
        self.assertEqual(result["estimated_delivery"], "2026-08-11T20:00:00")

    async def test_an_unknown_tracking_number_is_a_message(self):
        """FedEx answers 200 for a number it cannot find, with the reason ON the result;
        reading it as an empty result showed "Unknown" for a typo."""
        integration = await self._integration()
        with self.assertRaises(UserError) as caught:
            await integration.track_shipment("000000000000")
        self.assertIn("cannot be found", str(caught.exception))

    async def test_address_validation_round_trip(self):
        integration = await self._integration()
        result = await integration.validate_address(_shipment()["ship_to"])
        self.assertTrue(result["valid"])
        self.assertEqual(result["normalized"]["city"], "AUSTIN")

    async def test_an_international_label_carries_its_declaration(self):
        """US -> CA: `customsClearanceDetail` with a commodity per product (HS code,
        country of manufacture, value, weight — enforced by the mock) and FedEx's
        commercial invoice returned beside the label."""
        integration = await self._integration()
        shipment = dict(_shipment(ship_to_country="CA", city="Toronto", state="ON", zip="M5V2T6"),
                        customs=_customs())
        result = await integration.create_label(shipment, "INTERNATIONAL_PRIORITY")
        self.assertTrue(result["tracking_number"])
        self.assertEqual([d["name"] for d in result["documents"]], ["commercial_invoice"])

    async def test_a_line_without_origin_is_refused_by_name(self):
        integration = await self._integration()
        lines = [{"product": "Tamper", "description": "Tamper", "hs_code": "821599",
                  "origin_country": "", "quantity": 1.0, "unit_value": 20.0, "weight": 0.3}]
        shipment = dict(_shipment(ship_to_country="CA", city="Toronto", state="ON", zip="M5V2T6"),
                        customs=_customs(lines))
        with self.assertRaises(UserError) as caught:
            await integration.create_label(shipment, "INTERNATIONAL_PRIORITY")
        self.assertIn("no country of origin on Tamper", str(caught.exception))

    async def test_a_refused_shipment_reads_as_a_message(self):
        """No recipient phone: FedEx refuses with 400 and an `errors[]` body. The user
        sees what to fix and FedEx's reason, never a made-up phone number on the label."""
        integration = await self._integration()
        with self.assertRaises(UserError) as caught:
            await integration.create_label(_shipment(phone=""), "FEDEX_GROUND")
        message = str(caught.exception)
        self.assertIn("rejected the shipment details", message)
        self.assertIn("Phone number is required", message)
        self.assertNotIn("{", message)

    async def test_wrong_credentials_are_named(self):
        """A missing secret is refused at the token endpoint (401); the message says it is
        the credentials, and the call never goes on with an empty token."""
        Integration = get_model("Integration")
        broken = await Integration.create(
            name="FedEx (no secret)", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"), module=self.module.id)
        await broken.update(integration_mode="Test", sandbox_url=self.base_url,
                            fedex_client_id="another-client", fedex_account_number="740561073")
        broken = await self._integration(broken)
        with self.assertRaises(UserError) as caught:
            await broken.get_rates(_shipment())
        self.assertIn("credentials", str(caught.exception))
