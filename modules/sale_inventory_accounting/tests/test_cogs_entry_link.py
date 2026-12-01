# SPDX-License-Identifier: Apache-2.0
"""An invoice reaches the entries that recognize its cost of goods sold.

Recognition is a separate entry on the inventory journal (Dr COGS / Cr Deferred COGS), so
from the invoice it looked as if no cost had been booked. Each entry is now linked to the
sale line it recognizes for: the invoice counts and opens them — including the one its
delivery posts when the goods ship after the invoice — and the entry is the sale's to
change, never cancelled by hand.

Run with:
    ./fullfinity-server -c config.yaml test --module sale_inventory_accounting -k test_cogs_entry_link
"""

from fullfinity.engine.base import UserError, get_model
from fullfinity.modules.sale_inventory_accounting.tests.test_deferred_cogs import DeferredCogsBase


class CogsEntryLinkTest(DeferredCogsBase):
    async def _entries(self, order):
        await order.fetch_related("lines")
        return await get_model("JournalEntry").filter(
            cogs_sale_line__in=[line.id for line in order.lines], state="Posted",
        ).order_by("id").all()

    async def _count(self, doc):
        doc = await get_model("FinancialDocument").filter(id=doc.id).first()
        return doc.cogs_entry_count

    async def test_the_recognition_entry_is_linked_and_counted_on_the_invoice(self):
        order = await self._order(qty=4)
        await self._deliver(order)
        doc = await self._invoice(order)

        entries = await self._entries(order)
        self.assertEqual(len(entries), 1)
        self.assertEqual(await self._count(doc), 1)
        entry = await get_model("JournalEntry").filter(id=entries[0].id).prefetch_related("cogs_sale_order").first()
        self.assertEqual(entry.cogs_sale_order.id, order.id)

        action = await doc.action_view_cogs_entries()
        await order.fetch_related("lines")
        self.assertIn(f"cogs_sale_line__in=[{order.lines[0].id}]", str(action))

    async def test_an_invoice_finds_the_entry_its_later_delivery_posted(self):
        order = await self._order(qty=3)
        doc = await self._invoice(order)
        self.assertEqual(await self._count(doc), 0)  # nothing delivered, nothing recognized

        await self._deliver(order)
        self.assertAlmostEqual(await self._balance(self.cogs), 30.0, places=2)
        self.assertEqual(await self._count(doc), 1)

    async def test_cancelling_the_invoice_posts_a_counted_reversal(self):
        order = await self._order(qty=4)
        await self._deliver(order)
        doc = await self._invoice(order)
        await doc.cancel()  # the recompute posts the reversing entry

        self.assertEqual(len(await self._entries(order)), 2)
        self.assertAlmostEqual(await self._balance(self.cogs), 0.0, places=2)
        self.assertAlmostEqual(await self._balance(self.deferred), 40.0, places=2)
        # The cancelled invoice still reaches both: what it recognized and what undid it.
        self.assertEqual(await self._count(doc), 2)

    async def test_the_entry_cannot_be_cancelled_by_hand(self):
        order = await self._order(qty=2)
        await self._deliver(order)
        await self._invoice(order)
        entry = (await self._entries(order))[0]
        entry = await get_model("JournalEntry").filter(id=entry.id).first()
        self.assertEqual(entry.owner_count, 1)
        with self.assertRaises(UserError):
            await entry.action_cancel()
        self.assertAlmostEqual(await self._balance(self.cogs), 20.0, places=2)
