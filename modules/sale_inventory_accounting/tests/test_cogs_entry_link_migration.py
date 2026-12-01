# SPDX-License-Identifier: Apache-2.0
"""Fixture for sale_inventory_accounting ledger entry 1 — `link_cogs_entries_to_sale_lines`.

Recognition entries posted before the link existed carry only their reference
(``DCOGS-<order>``) and line labels (``Deferred COGS: <product>``). The migration links each
one whose order sold that product on exactly one line, and leaves an ambiguous one alone.

Run with:
    ./fullfinity-server -c config.yaml test --module sale_inventory_accounting -k test_cogs_entry_link_migration
"""

from fullfinity.engine.base import get_model
from fullfinity.modules.sale_inventory_accounting.migrations import link_cogs_entries_to_sale_lines
from fullfinity.modules.sale_inventory_accounting.tests.test_deferred_cogs import DeferredCogsBase


class CogsEntryLinkMigrationTest(DeferredCogsBase):
    async def _unlink(self, order):
        """The entries as the old release left them: no link to their line."""
        await order.fetch_related("lines")
        JournalEntry = get_model("JournalEntry")
        entries = await JournalEntry.filter(
            cogs_sale_line__in=[line.id for line in order.lines],
        ).all()
        self.assertTrue(entries)
        ids = [entry.id for entry in entries]
        # A posted entry refuses an ORM write, so the old state is staged in SQL.
        await JournalEntry.flush("JournalEntry")
        await self.env.conn.execute(
            "UPDATE journalentry SET cogs_sale_line_id = NULL WHERE id = ANY($1::bigint[])", ids,
        )
        return ids

    async def _links(self, ids):
        rows = await self.env.conn.fetch(
            "SELECT cogs_sale_line_id FROM journalentry WHERE id = ANY($1::bigint[]) ORDER BY id", ids,
        )
        return [row["cogs_sale_line_id"] for row in rows]

    async def test_a_legacy_entry_is_linked_to_its_line(self):
        order = await self._order(qty=4)
        await self._deliver(order)
        await self._invoice(order)
        ids = await self._unlink(order)
        self.assertEqual(await self._links(ids), [None])

        await link_cogs_entries_to_sale_lines(self.env)

        await order.fetch_related("lines")
        self.assertEqual(await self._links(ids), [order.lines[0].id])
        # Idempotent: a second run changes nothing.
        await link_cogs_entries_to_sale_lines(self.env)
        self.assertEqual(await self._links(ids), [order.lines[0].id])

    async def test_an_order_selling_the_product_on_two_lines_is_left_unlinked(self):
        # Two lines of the same product: the label no longer says which line it was.
        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
            invoice_policy="Ordered Quantities",
        )
        for qty in (2, 1):
            await get_model("SaleOrderLine").create(
                order=order.id, display_type="Product", description="DC Widget",
                product_variant=self.variant.id, quantity=qty, unit_price=25.0,
            )
        await order.action_confirm()
        order = await SaleOrder.filter(id=order.id).first()
        await self._deliver(order)
        await self._invoice(order)
        ids = await self._unlink(order)

        await link_cogs_entries_to_sale_lines(self.env)

        self.assertEqual(await self._links(ids), [None] * len(ids))
