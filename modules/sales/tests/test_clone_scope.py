# SPDX-License-Identifier: Apache-2.0
"""Duplicating a quotation copies its lines and NOTHING else.

`Model.clone()` bulk-creates a copy of every child of a cloneable OneToMany. Relational
fields therefore default to `clone=False` and composition opts in — otherwise a
"duplicate" click on a SaleOrder also manufactures subscriptions, projects, purchase and
manufacturing orders, returns and event registrations, because each of those modules
declares a ManyToOne back to SaleOrder and the engine auto-creates a reverse relation for
it. Those phantom documents are created silently; the bug surfaced only because one of
the reverse relations happened to be ACL-blocked and raised a 403 instead.

The structural test is the real guard: it holds no matter which modules are installed, so
installing a new app that points at SaleOrder can't quietly re-open the hole.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.fields import OneToMany, OneToOne


class TestSaleOrderCloneScope(TestCase):
    async def _order_with_lines(self):
        Contact = get_model("Contact")
        Product = get_model("Product")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")

        customer = await Contact.create(name="Clone Scope Customer")
        product = await Product.create(name="Clone Scope Widget", track_inventory=False)
        variant = await get_model("ProductVariant").filter(product=product.id).first()

        order = await SaleOrder.create(contact=customer.id)
        await SaleOrderLine.create(
            [
                {
                    "order": order.id,
                    "display_type": "Product",
                    "description": "Clone Scope Line A",
                    "product_variant": variant.id,
                    "quantity": 2,
                    "unit_price": 25.0,
                },
                {
                    "order": order.id,
                    "display_type": "Product",
                    "description": "Clone Scope Line B",
                    "product_variant": variant.id,
                    "quantity": 1,
                    "unit_price": 25.0,
                },
            ]
        )
        return await SaleOrder.filter(id=order.id).first()

    async def test_duplicate_copies_lines(self):
        """Composition still comes along — a duplicated quote is not an empty shell."""
        order = await self._order_with_lines()
        clone = await order.clone()

        await clone.fetch_related("lines")
        self.assertEqual(len(clone.lines), 2, "duplicated quotation lost its order lines")
        self.assertNotEqual(clone.id, order.id)

        # The copies belong to the clone, not the original.
        for line in clone.lines:
            self.assertEqual(line.order_id, clone.id)

        await order.fetch_related("lines")
        self.assertEqual(len(order.lines), 2, "cloning mutated the source order's lines")

    async def test_lines_is_the_only_cloneable_relation(self):
        """Every other relation on SaleOrder — declared or auto-generated — must be inert.

        Asserted over the composed model, so it covers reverse relations contributed by
        whichever modules are installed in this run.
        """
        SaleOrder = get_model("SaleOrder")
        cloneable = sorted(
            name
            for name, field in SaleOrder._fields.items()
            if isinstance(field, (OneToMany, OneToOne)) and field.clone
        )
        self.assertEqual(
            cloneable,
            ["lines"],
            f"Only SaleOrder.lines may be cloned, but these are cloneable: {cloneable}. "
            f"Duplicating an order would create phantom copies of those records. Add "
            f"clone=False (or drop clone=True) unless the relation is genuine composition.",
        )

    async def test_duplicate_starts_with_nothing_delivered_or_invoiced(self):
        """A copy of a fulfilled order has shipped and billed nothing.

        `qty_invoiced` is computed and resets itself; `qty_delivered` is a plain stored
        figure, so copying it made a brand-new quote claim goods it never shipped — the
        line read "Delivered" straight through confirmation and the invoice wizard
        offered to bill for it.
        """
        SaleOrderLine = get_model("SaleOrderLine")

        order = await self._order_with_lines()
        await order.fetch_related("lines")
        for line in order.lines:
            await SaleOrderLine.update(
                [line], ctx={"delivery_sync": True}, qty_delivered=line.quantity
            )

        clone = await order.clone()
        await clone.fetch_related("lines")
        self.assertTrue(clone.lines)
        for line in clone.lines:
            self.assertEqual(line.qty_delivered or 0.0, 0.0, "a copy has delivered nothing")
            self.assertEqual(line.qty_invoiced or 0.0, 0.0, "a copy has been invoiced for nothing")

        # The source order keeps its real figures.
        await order.fetch_related("lines")
        for line in order.lines:
            self.assertEqual(line.qty_delivered, line.quantity)
