# SPDX-License-Identifier: Apache-2.0
"""Changing a source field must move the mirrors that read it, on the OTHER model.

`SaleOrderLine.order_user` mirrors `order__user`: change the order's salesperson and every
line's mirrored salesperson follows. That propagation is the baseline every reporting
mirror rests on, and nothing asserted it — the cross-model refresh was dark across all five
module suites (~2,200 tests) when branch coverage was measured.

Deliberately asserted against the ROW, after a flush. The propagation is queued rather than
immediate, so an in-memory assertion would be checking the wrong moment.

A note on what is NOT here. The same code only assigns the new value when it is not None:

    if value is not None:
        setattr(related_instance, calculated_field, value)

which is the fill-not-refresh mistake already fixed in the page-level resolver, and it
would leave every dependent record holding the PREVIOUS value when a source is cleared.
It has no test because it cannot currently happen: every mirror source in the tree is a
required field (SaleOrder.contact, SaleOrder.user, Product.category are all NOT NULL), so
the branch is unreachable rather than untested. It becomes a live, silent defect the first
time someone declares a mirror over a nullable source — worth knowing when that happens.

Run with:
    ./fullfinity-server -c config.yaml test --module sales -k test_cross_model_mirror
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase


class TestCrossModelMirrorClears(TestCase):
    async def _a_user(self, name):
        User = get_model("User")
        return (await User.create(name=name, email=f"{name.replace(' ', '.').lower()}@x.test"))[0]

    async def _order_with_line(self):
        Contact = get_model("Contact")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")

        contact = (await Contact.create(name="Mirror Clear Customer", is_customer=True))[0]
        product = (await Product.create(name="Mirror Clear Product", sale_allowed=True))[0]
        variant = await ProductVariant.filter(product=product.id).first()

        self.rep = await self._a_user("Mirror Rep One")
        order = await SaleOrder.create(contact=contact.id, user=self.rep.id)
        order = order[0] if not hasattr(order, "id") else order
        line = await SaleOrderLine.create(
            order=order.id,
            product_variant=variant.id,
            quantity=1,
            display_type="Product",
            description="Mirror Clear Line",
        )
        line = line[0] if not hasattr(line, "id") else line
        return order, line, self.rep

    async def _line_row(self, line_id):
        SaleOrderLine = get_model("SaleOrderLine")
        await SaleOrderLine.flush()
        return await env_ctx.get().conn.fetchrow(
            f'SELECT order_user_id FROM "{SaleOrderLine._table_name}" WHERE id = $1', line_id
        )

    async def test_repointing_the_source_propagates_to_the_row(self):
        """The baseline every mirror depends on: change the source, the mirror follows."""
        order, line, rep = await self._order_with_line()
        self.assertEqual((await self._line_row(line.id))["order_user_id"], rep.id)

        other = await self._a_user("Mirror Rep Two")
        await order.update(user=other.id)

        self.assertEqual(
            (await self._line_row(line.id))["order_user_id"], other.id,
            "the order's salesperson changed but the line still mirrors the previous one",
        )
