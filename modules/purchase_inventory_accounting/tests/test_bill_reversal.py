# SPDX-License-Identifier: Apache-2.0
"""Reversing a vendor bill under perpetual inventory: the goods are un-billed, not returned.

A debit note made with Create Debit Note is linked to the bill's purchase order lines, so
the order's billed quantity comes back down. No goods move, so the books return to
"received, not billed": goods received not invoiced back at the receipt cost and the stock
back at what it was received at — the price variance the bill folded into the goods comes
back out. The next bill matches those goods again, and cancelling the reversal re-books it.

Run with:
    ./fullfinity-server -c config.yaml test --module purchase_inventory_accounting -k bill_reversal
"""

from fullfinity.engine.base import get_model

from fullfinity.modules.purchase_inventory_accounting.tests.test_purchase_variance import PurchaseVarianceBase


class BillReversalTest(PurchaseVarianceBase):
    async def _grir(self):
        lines = await get_model("JournalEntryLine").filter(
            account=self.grir.id, entry__state="Posted"
        ).all()
        return round(sum(l.debit - l.credit for l in lines), 2)

    async def _reverse(self, bill, quantity=None):
        await bill.action_create_reversal()
        debit = await get_model("FinancialDocument").filter(
            type="Debit Note", source_document=bill.number
        ).first()
        self.assertIsNotNone(debit)
        if quantity is not None:
            line = await get_model("FinancialDocumentLine").filter(
                financial_document=debit.id, display_type="Product"
            ).first()
            await line.update(quantity=quantity)
        await debit.post()
        return await get_model("FinancialDocument").filter(id=debit.id).first()

    async def _billed(self, po_line):
        return (await get_model("PurchaseOrderLine").filter(id=po_line.id).first()).qty_billed

    async def test_a_full_reversal_returns_the_books_to_received_not_billed(self):
        po_line = await self._receive(10, 8.0)
        bill = await self._bill_and_post(po_line, 10, 9.0)
        self.assertAlmostEqual(await self._inventory_value(), 90.0, places=2)
        self.assertAlmostEqual(await self._grir(), 0.0, places=2)

        await self._reverse(bill)
        self.assertEqual(await self._billed(po_line), 0.0, "the goods can be billed again")
        self.assertAlmostEqual(await self._inventory_value(), 80.0, places=2)
        self.assertAlmostEqual(await self._grir(), -80.0, places=2, msg="received, not billed")

        # The next bill matches the same goods again.
        await self._bill_and_post(po_line, 10, 9.0)
        self.assertEqual(await self._billed(po_line), 10.0)
        self.assertAlmostEqual(await self._inventory_value(), 90.0, places=2)
        self.assertAlmostEqual(await self._grir(), 0.0, places=2)

    async def test_a_partial_reversal_takes_back_its_share(self):
        po_line = await self._receive(10, 8.0)
        bill = await self._bill_and_post(po_line, 10, 9.0)
        await self._reverse(bill, quantity=4)
        self.assertEqual(await self._billed(po_line), 6.0)
        self.assertAlmostEqual(await self._inventory_value(), 86.0, places=2)
        self.assertAlmostEqual(await self._grir(), -32.0, places=2, msg="4 received at 8, not billed")

    async def test_cancelling_the_reversal_rebooks_the_bill(self):
        po_line = await self._receive(10, 8.0)
        bill = await self._bill_and_post(po_line, 10, 9.0)
        debit = await self._reverse(bill)
        await debit.cancel()
        self.assertEqual(await self._billed(po_line), 10.0)
        self.assertAlmostEqual(await self._inventory_value(), 90.0, places=2)
        self.assertAlmostEqual(await self._grir(), 0.0, places=2)

    async def test_a_bill_reversed_before_its_goods_arrive(self):
        po, po_line = await self._confirm_po(10, 8.0)
        bill = await self._bill_and_post(po_line, 10, 9.0)
        await self._reverse(bill)
        await self._validate_receipt(po)
        self.assertAlmostEqual(await self._inventory_value(), 80.0, places=2, msg="no bill left to vary from")
        self.assertAlmostEqual(await self._grir(), -80.0, places=2)
