# SPDX-License-Identifier: Apache-2.0
"""ENGINE: writing one row of a page must not settle its siblings' computed values.

`update()` recomputes a model's stored calculated fields through the PAGE the records came
from, and the hydrator runs the compute for every row on that page — not only the rows being
written. Just those rows are then persisted, and just their before/after is diffed. Every
other row is left holding a freshly computed value that was never written, and that value
becomes what the next diff compares against: updating one of those rows afterwards finds
"nothing changed", reports no change, and queues no cascade. Its own column lands correctly,
so the row looks right; what goes missing is everything DOWNSTREAM of it.

Reproduced here with three order lines and their order, because the shape needs a stored
calculated field on a child (`SaleOrderLine.subtotal`) and a rollup above it
(`SaleOrder.subtotal`, declared on `lines__subtotal`) — the lines must also come from ONE
page, which is what reading them through the parent gives. It is an ENGINE rule, not a sales
one: any model whose rows are written a row at a time from a shared page has it.

Run with:
    ./fullfinity-server -c config.yaml test --module sales -k test_page_recompute_isolation
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class PageRecomputeIsolationTest(TestCase):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.contact = (await get_model("Contact").create(name="Page Isolation Customer"))[0]
        cls.pricelist = await get_model("Pricelist").filter(active=True).first()
        product = (await get_model("Product").create(
            name="Page Isolation Widget", sale_price=100.0, track_inventory=False
        ))[0]
        cls.variant = await get_model("ProductVariant").filter(product=product.id).first()

    async def _order_with_lines(self, quantities):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await SaleOrder.create(contact=self.contact.id, pricelist=self.pricelist.id)
        for qty in quantities:
            await SaleOrderLine.create(
                order=order.id, display_type="Product", description="Page Isolation Widget",
                product_variant=self.variant.id, quantity=qty, unit_price=100.0,
            )
        return await SaleOrder.filter(id=order.id).first()

    async def _order_subtotal(self, order):
        return (await get_model("SaleOrder").filter(id=order.id).first()).subtotal

    async def test_each_row_written_from_one_page_cascades_to_its_parent(self):
        """Write the rows one at a time and watch the rollup after each.

        Reading the lines through the parent is what puts them on a single page — the
        condition for the leak. Written individually from separate reads they each cascade
        correctly, which is why this went unnoticed: it needs the rows to share a page, and
        sharing a page is the normal case for anything working through a document.
        """
        order = await self._order_with_lines([10.0, 5.0, 2.0])
        await order.fetch_related("lines")
        lines = sorted(order.lines, key=lambda l: l.id)
        self.assertEqual(await self._order_subtotal(order), 1700.0, "10+5+2 units at 100")

        await lines[0].update(unit_price=200.0)
        self.assertEqual(
            await self._order_subtotal(order), 2700.0,
            "first row: 2000 + 500 + 200",
        )

        await lines[1].update(unit_price=200.0)
        self.assertEqual(
            await self._order_subtotal(order), 3200.0,
            "second row: 2000 + 1000 + 200 — a total still reading 2700 means this write "
            "found its own computed value already settled by the FIRST write's page-wide "
            "recompute, saw nothing changed, and told nothing downstream",
        )

        await lines[2].update(unit_price=200.0)
        self.assertEqual(
            await self._order_subtotal(order), 3400.0,
            "third row: 2000 + 1000 + 400",
        )

    async def test_a_sibling_row_is_not_left_holding_an_unwritten_value(self):
        """The leak itself, one level below the cascade it breaks.

        Writing one row must leave its siblings' STORED values exactly as the database has
        them. A sibling carrying a recomputed figure nobody wrote is not merely untidy: that
        figure is what its own next write is diffed against.
        """
        order = await self._order_with_lines([10.0, 5.0])
        await order.fetch_related("lines")
        lines = sorted(order.lines, key=lambda l: l.id)

        await lines[0].update(unit_price=200.0)

        sibling = await get_model("SaleOrderLine").filter(id=lines[1].id).first()
        self.assertEqual(
            sibling.subtotal, 500.0,
            "the untouched row's stored subtotal is still 5 x 100 in the database",
        )
        self.assertEqual(
            lines[1].subtotal, 500.0,
            "and the copy held in memory must agree — a recomputed value that was never "
            "written must not read back as this row's committed state",
        )
