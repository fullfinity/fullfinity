# SPDX-License-Identifier: Apache-2.0
"""Saving an order with an automatic promotion takes the ordinary save paths.

Two saves used to fail with a 500 once a live automatic promotion applied:

- creating an order WITH its lines in one call. The order's stored `currency` mirror is
  cleared on create so it can be recomputed, which removes its key column; the promotion
  compute then reads it back through `fetch_related`, and a capped promotion converts the
  cap with `document.currency_id` — which raised "'currency' was not selected" although
  `document.currency` held the answer.
- changing a saved order's lines, which recomputes the order in a deferred cascade. The
  cascade grouped records by their changed values, and the stored discount allocation is
  a dict: hashing it raised "cannot use 'tuple' as a dict key".
"""

import uuid

from fullfinity.engine.base import get_model

from fullfinity.modules.sales.tests.test_sales import SalesTestBase


class TestOrderSavePaths(SalesTestBase):

    async def _capped_promotion(self):
        return await get_model("Promotion").create(
            code=f"SAVE-{uuid.uuid4().hex[:6]}", name="Seasonal", state="Active",
            trigger="Automatic", discount_type="Percentage", discount_percentage=10.0,
            max_discount_amount=100.0, company=self.company_a,
        )

    async def test_an_order_created_with_its_lines_takes_a_capped_promotion(self):
        await self._capped_promotion()
        order = await get_model("SaleOrder").create(
            contact=self.customer.id,
            company=self.company_a.id,
            pricelist=self.pricelist_usd.id,
            lines=[["create", {
                "product_variant": self.variant_a.id, "display_type": "Product",
                "description": "Chair", "quantity": 2, "unit_price": 150.0, "taxes": [],
            }]],
        )
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.automatic_discount, 30.0, places=2)

    async def test_changing_a_saved_orders_lines_recomputes_the_allocation(self):
        await self._capped_promotion()
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "taxes": [], "quantity": 1, "unit_price": 100.0}],
        )
        self.assertAlmostEqual(order.automatic_discount, 10.0, places=2)
        line = await get_model("SaleOrderLine").filter(order=order.id).first()
        await line.update(quantity=3)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.automatic_discount, 30.0, places=2)
        self.assertAlmostEqual(sum((order.discount_allocation or {}).values()), 30.0, places=2)

    async def test_lines_added_to_a_saved_order_recompute_the_allocation(self):
        await self._capped_promotion()
        order = await self._create_order_with_lines(
            [{"product_variant": self.variant_a.id, "taxes": [], "quantity": 1, "unit_price": 100.0}],
        )
        await order.update(lines=[
            ["create", {
                "product_variant": self.variant_a.id, "display_type": "Product",
                "description": "Another", "quantity": 1, "unit_price": 50.0, "taxes": [],
            }],
            ["create", {
                "product_variant": self.variant_a.id, "display_type": "Product",
                "description": "And another", "quantity": 1, "unit_price": 50.0, "taxes": [],
            }],
        ])
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.automatic_discount, 20.0, places=2)
