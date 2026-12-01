# SPDX-License-Identifier: Apache-2.0
"""Invoice Analysis's Cost of Sales equals the cost of goods sold the books post.

For posted invoices of shipped goods under perpetual inventory: an invoice's lines carry the
recognised unit cost, a credit note subtracts, and a credit note made by reversing an
invoice is tied to the same order lines — so the order can be invoiced again and the cost
recognised for the goods comes back off cost of goods sold with it.

Run with:
    ./fullfinity-server -c config.yaml test --module sale_inventory_accounting -k cost_of_sales_matches
"""

from fullfinity.engine.base import get_model

from fullfinity.modules.sale_inventory_accounting.tests.test_deferred_cogs import DeferredCogsBase


class CostOfSalesMatchesLedgerTest(DeferredCogsBase):
    async def _reported_cost(self, order):
        await order.fetch_related("lines")
        ids = [line.id for line in order.lines or []]
        lines = await get_model("FinancialDocumentLine").filter(
            sale_lines__id__in=ids, doc_state="Posted"
        ).all()
        return round(sum(line.cost_of_sales for line in lines), 2)

    async def test_an_invoice_and_its_reversal_agree_with_the_ledger(self):
        order = await self._order(qty=4)
        await self._deliver(order)
        invoice = await self._invoice(order)

        self.assertAlmostEqual(await self._balance(self.cogs), 40.0, places=2)
        self.assertAlmostEqual(await self._reported_cost(order), 40.0, places=2)

        await invoice.action_create_reversal()
        credit = await get_model("FinancialDocument").filter(
            type="Credit Note", source_document=invoice.number
        ).first()
        self.assertIsNotNone(credit)
        await credit.post()

        sale_line = await get_model("SaleOrderLine").filter(order=order.id, display_type="Product").first()
        self.assertEqual(sale_line.qty_invoiced, 0.0, "the credited goods can be invoiced again")
        self.assertAlmostEqual(await self._balance(self.cogs), 0.0, places=2)
        self.assertAlmostEqual(await self._reported_cost(order), 0.0, places=2)
