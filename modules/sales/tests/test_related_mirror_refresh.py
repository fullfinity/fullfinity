# SPDX-License-Identifier: Apache-2.0
"""A stored related mirror must refresh when the hop it reads THROUGH is rewritten.

`SaleOrderLine.contact` is `related_field="order__contact"`, stored. Writing the line's
`order` changes which record the mirror reads through, so the mirror has to move with it.

This is the same staleness class as a stored compute after a deferred write, but it
travels a different route: a mirror has no `calculate` function. Anything that refreshes
post-write state by looking up `field.calculate` skips mirrors entirely — they are
declared with `related_field` and nothing else.

Run with:
    ./fullfinity-server -c config.yaml test --module sales -k test_related_mirror
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestStoredRelatedMirrorRefreshesOnWrite(TestCase):
    async def setUp(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        product = (await Product.create(name="Mirror Product", sale_allowed=True))[0]
        self.variant = await ProductVariant.filter(product=product.id).first()

    async def _line(self, order):
        SaleOrderLine = get_model("SaleOrderLine")
        line = await SaleOrderLine.create(
            order=order.id,
            product_variant=self.variant.id,
            quantity=1,
            display_type="Product",
            description="Mirror Line",
        )
        return line[0] if not hasattr(line, "id") else line

    async def _order(self, contact):
        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.create(contact=contact.id)
        return order[0] if not hasattr(order, "id") else order

    async def test_mirror_follows_the_hop_it_reads_through(self):
        Contact = get_model("Contact")
        SaleOrderLine = get_model("SaleOrderLine")

        first = (await Contact.create(name="Mirror Contact A", is_customer=True))[0]
        second = (await Contact.create(name="Mirror Contact B", is_customer=True))[0]

        order_a = await self._order(first)
        order_b = await self._order(second)

        line = await self._line(order_a)
        self.assertEqual(line.order_contact_id, first.id)

        await line.update(order=order_b.id)

        self.assertEqual(
            line.order_contact_id, second.id,
            "the line moved to another order but its mirrored contact still reads the old one",
        )

    async def test_the_database_agrees(self):
        """The row must be right too — this pins that the mirror is genuinely recomputed,
        not just patched in memory."""
        Contact = get_model("Contact")
        SaleOrderLine = get_model("SaleOrderLine")

        first = (await Contact.create(name="Mirror DB A", is_customer=True))[0]
        second = (await Contact.create(name="Mirror DB B", is_customer=True))[0]

        order_a = await self._order(first)
        order_b = await self._order(second)

        line = await self._line(order_a)
        await line.update(order=order_b.id)
        await SaleOrderLine.flush()

        fresh = await SaleOrderLine.filter(id=line.id).first()
        self.assertEqual(fresh.order_contact_id, second.id)
