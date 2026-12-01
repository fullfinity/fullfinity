# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Royal Mail (Click & Drop + Tracking API v2) driven over REAL HTTP, against the
spec-shaped mock in `tests/carrier_mock.py` (Click & Drop swagger v1). Nothing patched.

Run with:
    ./fullfinity-server -c config.yaml test --module shipping_royal_mail -k AgainstMock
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


def _shipment(reference="WH/OUT/0004", weight=1.2):
    return {
        "ship_from": {"name": "Depot", "city": "Leeds", "zip": "LS1 4AP", "country_code": "GB"},
        "ship_to": {"name": "Jane Roe", "street": "5 High St", "city": "York", "zip": "YO1 7HH",
                    "country_code": "GB", "phone": "01904550100"},
        "packages": [{"weight": weight, "length": 0, "width": 0, "height": 0, "value": 30.0}],
        "total_value": 30.0,
        "currency": "GBP",
        "reference": reference,
    }


class RoyalMailAgainstMockTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        cls.server = _load_mock().serve(port=0, quiet=True)
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

        Integration = get_model("Integration")
        cls.module = await get_model("Module").filter(identifier="shipping_royal_mail").first()
        assert cls.module is not None, "shipping_royal_mail must be installed for these tests"
        cls.integration = await Integration.create(
            name="Royal Mail (mock)", integration_category="Shipping", provides=await get_model("Integration").provides_commands("shipping"), module=cls.module.id,
        )
        await cls.integration.update(
            integration_mode="Test", sandbox_url=cls.base_url, royalmail_api_key="mock-key",
            royalmail_client_id="mock-id", royalmail_client_secret="mock-secret",
        )

    @classmethod
    async def tearDownClass(cls):
        cls.server.shutdown()

    async def _integration(self):
        Integration = get_model("Integration")
        return await Integration.filter(id=self.integration.id).prefetch_related("module").first()

    async def test_a_label_round_trip(self):
        integration = await self._integration()
        result = await integration.create_label(_shipment(), "TPS")
        self.assertTrue(result["tracking_number"].endswith("GB"))
        self.assertTrue(base64.b64decode(result["label_data"]).startswith(b"%PDF"))

    async def test_a_heavy_parcel_is_declared_in_its_format(self):
        """5 kg is not a small parcel (2 kg max) — sending `smallParcel` for everything was
        refused for every parcel over 2 kg."""
        integration = await self._integration()
        result = await integration.create_label(_shipment(weight=5.0), "TPS")
        self.assertTrue(result["tracking_number"])

    async def test_a_failed_order_reports_royal_mails_reason(self):
        integration = await self._integration()
        with self.assertRaises(UserError) as caught:
            await integration.create_label(_shipment(reference="MOCK-FAIL-1"), "TPS")
        self.assertIn("Postcode is invalid", str(caught.exception))

    async def test_an_order_without_a_label_is_refused(self):
        """Click & Drop creates the order but no label (non-OBA accounts): that used to be
        stored as a booked shipment with an empty label."""
        integration = await self._integration()
        with self.assertRaises(UserError) as caught:
            await integration.create_label(_shipment(reference="MOCK-NOLABEL-1"), "TPS")
        self.assertIn("Label generation is not available", str(caught.exception))

    async def test_tracking_round_trip(self):
        integration = await self._integration()
        result = await integration.track_shipment("AB1234567890GB")
        self.assertIn("Leeds Mail Centre", result["status"])
        self.assertEqual(result["estimated_delivery"], "2026-08-11T00:00:00+01:00")
