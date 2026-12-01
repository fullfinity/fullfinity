# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""DHL Express driven end to end over REAL HTTP, against a spec-shaped mock.

`test_dhl_provider.py` patches `_dhl_request` and asserts the mapping against dicts this
repo wrote, which cannot catch a wrong path, a dropped auth header, a field sent in the
wrong place or a required one left out. `tests/carrier_mock.py` serves MyDHL API's
published shapes (dpdhl-express-api 3.3.1), checks Basic auth and the fields the spec
marks required, and the integration's Sandbox URL points at it — so the provider's real
httpx calls, URL construction, headers and parsing all run. Nothing here is patched.

Run with:
    ./fullfinity-server -c config.yaml test --module shipping_dhl -k AgainstMock
"""

import base64
import importlib.util
import os
import socket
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


def _shipment(ship_to_country="DE", **ship_to):
    return {
        "ship_from": {"name": "Depot", "company": "Acme GmbH", "street": "1 Depot Rd",
                      "city": "Berlin", "zip": "10115", "country_code": "DE",
                      "phone": "+4930123456", "email": "ship@acme.example"},
        "ship_to": {"name": "Jane Roe", "street": "5 High St", "city": "Munich", "zip": "80331",
                    "country_code": ship_to_country, "phone": "+4989123456", **ship_to},
        "packages": [{"weight": 2.04, "length": 20.2, "width": 15, "height": 10, "value": 100.0}],
        "total_value": 100.0,
        "currency": "EUR",
        "reference": "WH/OUT/0001",
    }


def _customs(lines=None, currency="EUR", **overrides):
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


class DhlAgainstMockTest(TestCase):
    """One mock per class, on an ephemeral port so parallel runs never collide."""

    @classmethod
    async def setUpClass(cls):
        cls.server = _load_mock().serve(port=0, quiet=True)
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

        Integration = get_model("Integration")
        cls.module = await get_model("Module").filter(identifier="shipping_dhl").first()
        assert cls.module is not None, "shipping_dhl must be installed for these tests"
        cls.integration = await Integration.create(
            name="DHL (mock)", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"), module=cls.module.id,
        )
        # Test mode + a Sandbox URL: every request goes to the mock, not DHL.
        await cls.integration.update(
            integration_mode="Test", sandbox_url=cls.base_url,
            dhl_api_key="mock-key", dhl_api_secret="mock-secret", dhl_account_number="123456789",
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
        self.assertEqual((await integration._dhl_base_url()), self.base_url)

    async def test_rates_quote_the_billing_currency(self):
        """DHL prices each product up to three times (base, public, billing) in no promised
        order; the quote must be the BILLC one, not whichever came first."""
        integration = await self._integration()
        rates = await integration.get_rates(_shipment())
        worldwide = next(r for r in rates if r["service"] == "P")
        self.assertEqual((worldwide["price"], worldwide["currency"]), (42.5, "GBP"))
        self.assertEqual(worldwide["transit_days"], 2)

    async def test_a_label_round_trip_records_its_cost(self):
        """`getRateEstimates` is a BODY field: sent as a query parameter it was ignored and
        every label recorded a cost of zero. The mock returns charges only when asked."""
        integration = await self._integration()
        result = await integration.create_label(_shipment(), "N")
        self.assertTrue(result["tracking_number"])
        self.assertEqual(result["carrier_shipment_id"], result["tracking_number"])
        self.assertTrue(base64.b64decode(result["label_data"]).startswith(b"%PDF"))
        self.assertEqual((result["cost"], result["currency"]), (42.5, "GBP"))

    async def test_intra_eu_shipments_are_booked(self):
        """Inside the EU customs union a DHL shipment is non-dutiable — no declaration."""
        integration = await self._integration()
        result = await integration.create_label(_shipment("FR", city="Paris", zip="75001"), "U")
        self.assertTrue(result["tracking_number"])

    async def test_an_international_label_carries_its_declaration(self):
        """DE -> US is dutiable: the goods are declared (`isCustomsDeclarable`, declared
        value, an export line per product with HS code and origin — all enforced by the
        mock, which refuses a non-dutiable booking on this lane) and DHL's commercial
        invoice comes back beside the label."""
        integration = await self._integration()
        shipment = dict(_shipment("US", city="New York", zip="10001"), customs=_customs())
        result = await integration.create_label(shipment, "P")
        self.assertTrue(result["tracking_number"])
        self.assertEqual([d["name"] for d in result["documents"]], ["commercial_invoice"])
        self.assertTrue(base64.b64decode(result["documents"][0]["data"]).startswith(b"%PDF"))

    async def test_an_international_quote_prices_goods(self):
        integration = await self._integration()
        shipment = dict(_shipment("US", city="New York", zip="10001"), customs=_customs())
        rates = await integration.get_rates(shipment)
        self.assertTrue(rates)

    async def test_a_line_without_hs_code_or_origin_is_refused_by_name(self):
        """A declaration customs cannot accept is refused before DHL is called, naming the
        product and what it lacks — never booked with the gap."""
        integration = await self._integration()
        lines = [{"product": "Grinder", "description": "Grinder", "hs_code": "", "origin_country": "DE",
                  "quantity": 1.0, "unit_value": 80.0, "weight": 2.0},
                 {"product": "Tamper", "description": "Tamper", "hs_code": "821599", "origin_country": "",
                  "quantity": 1.0, "unit_value": 20.0, "weight": 0.3}]
        shipment = dict(_shipment("US", city="New York", zip="10001"), customs=_customs(lines))
        with self.assertRaises(UserError) as caught:
            await integration.create_label(shipment, "P")
        message = str(caught.exception)
        self.assertIn("no HS code on Grinder", message)
        self.assertIn("no country of origin on Tamper", message)

    async def test_a_refused_shipment_reads_as_a_message(self):
        """No phone on the receiver: DHL refuses with 400. The user sees what to fix and
        DHL's own reason — not a traceback, not a JSON blob."""
        integration = await self._integration()
        with self.assertRaises(UserError) as caught:
            await integration.create_label(_shipment(phone=""), "N")
        message = str(caught.exception)
        self.assertIn("rejected the shipment details", message)
        self.assertIn("receiverDetails.contactInformation.phone", message)
        self.assertNotIn("{", message)

    async def test_tracking_reports_the_parcel_not_the_lookup(self):
        """`shipments[].status` is the LOOKUP's status ("Success"); the parcel's state is
        its latest event."""
        integration = await self._integration()
        result = await integration.track_shipment("1234567890")
        self.assertEqual(result["status"], "Processed at Leipzig - Germany")
        self.assertEqual(result["checkpoints"][0]["timestamp"], "2026-08-08 09:14:00")
        self.assertEqual(result["checkpoints"][0]["location"], "Leipzig - Germany")
        self.assertEqual(result["estimated_delivery"], "2026-08-11")

    async def test_an_unknown_tracking_number_is_a_message(self):
        integration = await self._integration()
        with self.assertRaises(UserError) as caught:
            await integration.track_shipment("0000000000")
        self.assertIn("no record", str(caught.exception))

    async def test_address_validation_round_trip(self):
        integration = await self._integration()
        result = await integration.validate_address(_shipment()["ship_to"])
        self.assertTrue(result["valid"])
        self.assertEqual(result["normalized"]["zip"], "80331")

    async def test_wrong_credentials_are_named(self):
        """A blank secret reaches DHL as a broken Basic header and is refused 401; the
        message says it is the credentials."""
        Integration = get_model("Integration")
        broken = await Integration.create(
            name="DHL (no secret)", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"), module=self.module.id)
        await broken.update(integration_mode="Test", sandbox_url=self.base_url,
                            dhl_api_key="mock-key", dhl_account_number="123456789")
        broken = await self._integration(broken)
        with self.assertRaises(UserError) as caught:
            await broken.get_rates(_shipment())
        self.assertIn("credentials", str(caught.exception))

    async def test_an_unreachable_carrier_is_a_message(self):
        """A network failure is reported as one, not as an httpx traceback."""
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            dead_port = probe.getsockname()[1]
        Integration = get_model("Integration")
        offline = await Integration.create(
            name="DHL (offline)", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"), module=self.module.id)
        await offline.update(integration_mode="Test", sandbox_url=f"http://127.0.0.1:{dead_port}",
                             dhl_api_key="k", dhl_api_secret="s", dhl_account_number="1")
        offline = await self._integration(offline)
        with self.assertRaises(UserError) as caught:
            await offline.get_rates(_shipment())
        self.assertIn("Could not reach", str(caught.exception))
