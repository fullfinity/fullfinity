# SPDX-License-Identifier: Apache-2.0
"""An order created WITH its lines, in one call, the way an API client or an assistant does.

Two silent failures met on that path, found by driving the MCP server with a real client:

* The create died on `pricelist_id`. A create carrying child commands skipped precomputing
  every stored compute, including the REQUIRED pricelist — a compute over the customer and
  company that the lines cannot affect — so its NOT NULL column reached the INSERT empty.
* Once it went through, every line was priced at 0. Only the form's product effect priced a
  line; the create backstop filled cost, unit, product and taxes but not the price, so an
  order made any other way totalled nothing, with no error anywhere.
"""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestAnOrderCreatedWithItsLines(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        unique = uuid.uuid4().hex[:6]
        cls.customer = await get_model("Contact").create(
            name=f"One Call Customer {unique}", entity_type="Company"
        )
        product = await get_model("Product").create(
            name=f"One Call Widget {unique}", sale_price=100.0, sale_allowed=True,
            track_inventory=False,
        )
        cls.variant = await get_model("ProductVariant").filter(product=product.id).first()

    async def _order(self, **line):
        order = await get_model("SaleOrder").create(
            contact=self.customer.id,
            lines=[["create", {"product_variant": self.variant.id, "quantity": 3, **line}]],
        )
        return (
            await get_model("SaleOrder").filter(id=order[0].id).prefetch_related("lines").first()
        )

    async def test_the_order_resolves_its_terms_in_the_same_call(self):
        order = await self._order()
        self.assertIsNotNone(order.pricelist_id, "the required pricelist reached the INSERT")
        self.assertIsNotNone(order.currency_id, "and so did the currency it carries")

    async def test_a_line_is_priced_without_the_form(self):
        order = await self._order()
        line = order.lines[0]
        self.assertEqual(line.unit_price, 100.0)
        self.assertEqual(line.subtotal, 300.0)
        self.assertEqual(order.subtotal, 300.0, "the order totals what its lines charge")
        self.assertIn("One Call Widget", line.description)

    async def test_a_price_the_caller_gives_stands(self):
        order = await self._order(unit_price=42.0)
        self.assertEqual(order.lines[0].unit_price, 42.0)

    async def test_a_line_given_away_stays_free(self):
        """Zero is an answer: the derivation runs only when the price is ABSENT."""
        order = await self._order(unit_price=0.0)
        self.assertEqual(order.lines[0].unit_price, 0.0)
