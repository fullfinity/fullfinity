# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A quotation carries the tax Stripe will charge — calculated on request and again when the
order is confirmed — against the same spec-shaped Stripe Tax mock as the invoices.

Run with:
    ./fullfinity-server -c config.yaml test --module sale_tax_stripe
"""
import importlib.util
import os
import threading

from fullfinity.engine.base import UserError, as_company, get_model
from fullfinity.engine.testing import TestCase


def _load_mock():
    root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", ".."))
    spec = importlib.util.spec_from_file_location(
        "stripe_tax_mock", os.path.join(root, "tests", "stripe_tax_mock.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SaleOrderStripeTaxTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        cls.mock = _load_mock()
        cls.server = cls.mock.serve(port=0, quiet=True)
        cls.base_url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    async def tearDownClass(cls):
        cls.server.shutdown()

    async def setUp(self):
        await super().setUp()
        usa = await get_model("Country").filter(code="USA").first()
        usd = await get_model("Currency").filter(name="USD").include_archived().first()
        self.company = (await get_model("Company").create(
            name="Elliott Bay Outfitters", currency=usd.id, country=usa.id,
        ))[0]
        washington = await get_model("CountryState").filter(code="US-WA").first()
        self.customer = (await get_model("Contact").create(
            name="Capitol Hill Cycles", is_customer=True, street="1520 E Olive Way", city="Seattle",
            state=washington.id, zip="98122", country=usa.id,
        ))[0]
        product = (await get_model("Product").create(name="Touring Bicycle", sale_allowed=True))[0]
        self.variant = await get_model("ProductVariant").filter(product=product.id).first()
        module = await get_model("Module").filter(identifier="tax_stripe").first()
        Integration = get_model("Integration")
        integration = await Integration.filter(identifier="tax_stripe").first()
        if integration is None:
            integration = (await Integration.create(
                name="Stripe Tax", identifier="tax_stripe", module=module.id, integration_category="Accounting",
            ))[0]
        with as_company(self.company.id):
            await integration.update(enabled=True, integration_mode="Test", sandbox_url=self.base_url,
                                     stripe_tax_key="rk_test_mock")

    async def _quote(self, price):
        with as_company(self.company.id):
            order = (await get_model("SaleOrder").create(contact=self.customer.id, company=self.company.id))[0]
            await get_model("SaleOrderLine").create(
                order=order.id, display_type="Product", quantity=2, product_variant=self.variant.id,
                unit_price=price, taxes=[["set", []]],
            )
            return await get_model("SaleOrder").filter(id=order.id).first()

    async def _reload(self, order):
        return await get_model("SaleOrder").filter(id=order.id).prefetch_related("lines", "lines__taxes").first()

    async def test_calculate_tax_puts_stripes_jurisdictions_on_the_quote(self):
        order = await self._quote(250.0)
        with as_company(self.company.id):
            await order.action_stripe_calculate_tax()
        order = await self._reload(order)
        self.assertEqual(sorted(t.name for t in order.lines[0].taxes),
                         ["Seattle Sales and Use Tax 3.85%", "Washington Sales and Use Tax 6.5%"])
        self.assertAlmostEqual(order.stripe_tax_amount, 51.75, places=2)   # 500 × 10.35%

    async def test_confirming_calculates_the_tax_the_customer_agrees_to(self):
        order = await self._quote(100.0)
        with as_company(self.company.id):
            await order.action_confirm()
        order = await self._reload(order)
        self.assertEqual(order.state, "Confirmed")
        self.assertEqual(len(order.lines[0].taxes), 2)
        self.assertEqual([r["path"] for r in self.mock.STATE["requests"]][-1], "/v1/tax/calculations")

    async def test_a_confirmed_order_is_not_recalculated_by_hand(self):
        order = await self._quote(100.0)
        with as_company(self.company.id):
            await order.action_confirm()
            with self.assertRaises(UserError):
                await (await self._reload(order)).action_stripe_calculate_tax()
