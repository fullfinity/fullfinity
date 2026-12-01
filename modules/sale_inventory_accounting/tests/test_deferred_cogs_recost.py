# SPDX-License-Identifier: Apache-2.0
"""A back-dated receipt re-costs a sale's delivery — and the cost it recognized follows.

Run with:
    ./fullfinity-server -c config.yaml test --module sale_inventory_accounting -k recost
"""

from datetime import timedelta

from fullfinity.engine.base import get_model, utc_now

from fullfinity.modules.sale_inventory_accounting.tests.test_deferred_cogs import DeferredCogsBase


class DeferredCogsRecostTest(DeferredCogsBase):
    async def test_recosted_delivery_moves_recognized_cogs(self):
        """4 shipped (day −2) from 10 @ 10 received day −10: 40 deferred, then recognized by
        the invoice. Paperwork for 10 @ 5 received day −12 arrives: the 4 shipped were
        those, 20 — both the deferral and the recognized cost of sales come down by 20."""
        now = utc_now()
        await self.category.update(costing_method="FIFO")
        TransferMove = get_model("TransferMove")
        supplier = await get_model("Location").create(name="DC Supplier", location_type="Supplier")

        async def receive(qty, cost, days_ago):
            await TransferMove.record(
                product_variant=self.variant, quantity=qty, source_location=supplier,
                dest_location=self.stock_loc, move_type="Receipt", unit_cost=cost,
                move_date=now - timedelta(days=days_ago),
            )

        await receive(10, 10.0, days_ago=10)
        order = await self._order(qty=4)
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")
        delivery = await Transfer.filter(origin=order.name, state__nin=["Cancelled"]).first()
        for line in await TransferLine.filter(transfer=delivery).all():
            await line.update(done_qty=line.planned_qty)
        delivery = await Transfer.filter(id=delivery.id).first()
        await delivery.update(effective_date=now - timedelta(days=2))
        await delivery.action_validate()
        await self._invoice(order)
        self.assertAlmostEqual(await self._balance(self.cogs), 40.0, places=2)
        self.assertAlmostEqual(await self._balance(self.deferred), 0.0, places=2)

        await receive(10, 5.0, days_ago=12)

        self.assertAlmostEqual(await self._balance(self.cogs), 20.0, places=2)
        self.assertAlmostEqual(await self._balance(self.deferred), 0.0, places=2)
        self.assertAlmostEqual(await self._balance(self.valuation), 130.0, places=2)
        await order.fetch_related("lines")
        line = [l for l in order.lines if l.product_variant_id == self.variant.id][0]
        line = await get_model("SaleOrderLine").filter(id=line.id).first()
        self.assertAlmostEqual(line.deferred_cogs_recognized_amount, 20.0, places=2)
        # The invoice reports the margin against what the books now say the goods cost.
        invoice_line = await get_model("FinancialDocumentLine").filter(sale_lines__id=line.id).first()
        self.assertAlmostEqual(invoice_line.cost, 5.0, places=2)
