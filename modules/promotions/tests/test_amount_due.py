# SPDX-License-Identifier: Apache-2.0
"""SaleOrder.amount_due (total minus applied gift cards) — added by promotions."""

from fullfinity.engine.base import get_model

from fullfinity.modules.sales.tests.test_sale_computed import SaleComputedTestBase


class TestSaleOrderAmountDue(SaleComputedTestBase):
    """Test SaleOrder.compute_amount_due."""

    async def test_amount_due_equals_total_no_gift_card(self):
        """amount_due = total when no gift cards applied."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        if not self.variant:
            self.skipTest("product variant fixture not found")

        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=self.pricelist.id,
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Test",
            product_variant=self.variant.id,
            quantity=2,
            unit_price=50.0,
        )
        order = await SaleOrder.filter(id=order.id).first()
        self.assertAlmostEqual(
            float(order.amount_due or 0),
            float(order.total or 0),
            places=2,
        )

    async def test_amount_due_non_negative(self):
        """amount_due is never negative."""
        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=self.pricelist.id,
        )
        order = await SaleOrder.filter(id=order.id).first()
        self.assertGreaterEqual(float(order.amount_due or 0), 0.0)
