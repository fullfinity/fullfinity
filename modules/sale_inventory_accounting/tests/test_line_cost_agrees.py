# SPDX-License-Identifier: Apache-2.0
"""A sale line's cost is one answer: the order's margin, the cost of sales and the invoice.

The line's cost used to be a typed figure snapshotted from the product, the books costed the
goods from the layers the delivery consumed, and a margin read off the invoice (a commission)
re-read the product's cost on the day it was worked out — three answers that drifted apart
without a word whenever the product was revalued. Now the line estimates from the product
until the goods ship, then reports what they cost the books, and the invoice line answers
from the sale line.

Run with:
    ./fullfinity-server -c config.yaml test --module sale_inventory_accounting -k test_line_cost_agrees
"""

from fullfinity.engine.base import get_model

from fullfinity.modules.sale_inventory_accounting.tests.test_deferred_cogs import DeferredCogsBase


class TestLineCostAgrees(DeferredCogsBase):
    async def _line(self, order):
        return await get_model("SaleOrderLine").filter(order=order.id, display_type="Product").first()

    async def test_order_books_and_invoice_report_one_cost(self):
        order = await self._order(qty=4, price=25.0)
        self.assertAlmostEqual((await self._line(order)).cost, 10.0, places=2, msg="estimated from the product")

        # Revalued before shipping: a quoted margin does not move with it ...
        await self.product.update(cost_price=12.0)
        self.assertAlmostEqual((await self._line(order)).cost, 10.0, places=2)

        # ... but the goods ship at 12, and that is what the line now reports.
        await self._deliver(order)
        line = await self._line(order)
        self.assertAlmostEqual(line.cost, 12.0, places=2, msg="actual once shipped")
        self.assertAlmostEqual(line.margin, 100.0 - 48.0, places=2)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.total_cost, 48.0, places=2)
        self.assertAlmostEqual(order.margin, 52.0, places=2)

        # Revalued again before invoicing: the books, the line and the invoice all stay at 12.
        await self.product.update(cost_price=15.0)
        doc = await self._invoice(order)
        self.assertAlmostEqual(await self._balance(self.cogs), 48.0, places=2)
        self.assertAlmostEqual((await self._line(order)).cost, 12.0, places=2)
        await doc.fetch_related("lines")
        invoice_line = next(l for l in doc.lines if l.display_type == "Product")
        self.assertAlmostEqual(invoice_line.cost, 12.0, places=2)

    async def test_a_dozen_costs_twelve_units(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        dozen = await get_model("UoM").filter(identifier="uom_dozen").first()
        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="DC Widget dozen",
            product_variant=self.variant.id, quantity=1, uom=dozen.id, unit_price=200.0,
        )
        self.assertAlmostEqual((await self._line(order)).cost, 120.0, places=2)
        await order.action_confirm()
        order = await SaleOrder.filter(id=order.id).first()
        await self._deliver(order)
        line = await self._line(order)
        self.assertAlmostEqual(line.cost, 120.0, places=2, msg="per dozen, from twelve shipped units")
        self.assertAlmostEqual(line.margin, 80.0, places=2)
