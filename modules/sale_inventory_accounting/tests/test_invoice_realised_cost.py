# SPDX-License-Identifier: Apache-2.0
"""Under perpetual inventory, an invoice's cost is the cost the books recognise as COGS.

Billed from an order, an invoice line starts at the order line's cost — its estimate until
the goods ship. Once goods have
shipped, what they cost the books is the delivered unit cost, which COGS is recognised at —
so the invoice line takes it, whichever came first, and the invoice margins add up to the
gross margin in the ledger. (A recost following through is pinned in the recost test.)

Run with:
    ./fullfinity-server -c config.yaml test --module sale_inventory_accounting -k realised_cost
"""

from fullfinity.engine.base import get_model

from fullfinity.modules.sale_inventory_accounting.tests.test_deferred_cogs import DeferredCogsBase


class InvoiceRealisedCostTest(DeferredCogsBase):
    async def _order_then_revalued(self, qty, revalued_cost):
        """An order quoted at the product's cost (10), whose stock is then revalued — so the
        goods ship at a cost other than the one the order was estimated at."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        line = await SaleOrderLine.create(
            order=order.id, display_type="Product", description="DC Widget",
            product_variant=self.variant.id, quantity=qty, unit_price=25.0,
        )
        await order.action_confirm()
        await self.product.update(cost_price=revalued_cost)
        return await SaleOrder.filter(id=order.id).first(), line

    async def _invoice_line(self, sale_line):
        return await get_model("FinancialDocumentLine").filter(
            sale_lines__id=sale_line.id
        ).prefetch_related("financial_document").first()

    async def test_shipped_goods_are_costed_at_what_the_books_recognise(self):
        order, sale_line = await self._order_then_revalued(qty=4, revalued_cost=13.0)
        await self._deliver(order)
        doc = await self._invoice(order)

        line = await self._invoice_line(sale_line)
        self.assertAlmostEqual(line.cost, 13.0, places=2, msg="the delivered cost, not the quote's 10")
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        self.assertAlmostEqual(doc.total_cost, await self._balance(self.cogs), places=2)
        self.assertAlmostEqual(doc.margin, 100.0 - 52.0, places=2)

    async def test_an_invoice_before_delivery_takes_the_cost_when_the_goods_ship(self):
        order, sale_line = await self._order_then_revalued(qty=3, revalued_cost=13.0)
        await self._invoice(order)
        line = await self._invoice_line(sale_line)
        self.assertAlmostEqual(line.cost, 10.0, places=2, msg="nothing shipped: the order's cost")

        await self._deliver(order)
        line = await self._invoice_line(sale_line)
        self.assertEqual(line.financial_document.state, "Posted")
        self.assertAlmostEqual(line.cost, 13.0, places=2)
        doc = await get_model("FinancialDocument").filter(id=line.financial_document.id).first()
        self.assertAlmostEqual(doc.total_cost, await self._balance(self.cogs), places=2)
