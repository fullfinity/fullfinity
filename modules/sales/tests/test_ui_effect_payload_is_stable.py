# SPDX-License-Identifier: Apache-2.0
"""ENGINE: what a compute FETCHES cannot change what a ui-effect SENDS.

A calculated field on a child reaches through relations for perfectly ordinary reasons — a
currency's rounding, a company, a date. If that hydration could reach the response, the
consequence would land somewhere no one would look: the browser writes returned values into
the row's pending changes, so a parent arriving on a line is submitted on the next save as a
parent the ROW is setting, and the save is refused. Nothing in the compute's neighbourhood
would hint at it, and the developer who added the `fetch_related` would have no way to know.

The response is declaration-shaped instead: a child row carries its scalars plus exactly the
nested relations the view asked for. Hydration is invisible to it. That is the property these
tests exist to keep — it is not obvious from reading the serializer, and it is the kind of
thing a well-meaning optimisation could quietly remove.

Run with:
    ./fullfinity-server -c config.yaml test --module sales -k test_ui_effect_payload_is_stable
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import serialize


class UiEffectPayloadIsStableTest(TestCase):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.contact = (await get_model("Contact").create(name="Payload Stability Customer"))[0]
        cls.pricelist = await get_model("Pricelist").filter(active=True).first()
        product = (await get_model("Product").create(
            name="Payload Stability Widget", sale_price=100.0, track_inventory=False
        ))[0]
        cls.variant = await get_model("ProductVariant").filter(product=product.id).first()

    async def _order_with_a_line(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await SaleOrder.create(contact=self.contact.id, pricelist=self.pricelist.id)
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="Payload Stability Widget",
            product_variant=self.variant.id, quantity=2.0, unit_price=50.0,
        )
        loaded = await SaleOrder.filter(id=order.id).first()
        await loaded.fetch_related("lines")
        return loaded

    # The paths a form actually declares for an embedded line grid.
    SPEC = ["lines", "lines__unit_price", "lines__subtotal", "lines__quantity"]

    async def test_hydrating_a_relation_in_a_compute_does_not_change_the_payload(self):
        """The guarantee itself, stated as a comparison rather than an assumption."""
        untouched = await self._order_with_a_line()
        before = await serialize(untouched, list(self.SPEC))

        hydrated = await self._order_with_a_line()
        for line in hydrated.lines:
            # Exactly what a compute does when it wants the order's currency rounding.
            await line.fetch_related("order", "order__currency", "order__company")
        after = await serialize(hydrated, list(self.SPEC))

        before_keys = sorted((before.get("lines") or [{}])[0].keys())
        after_keys = sorted((after.get("lines") or [{}])[0].keys())
        self.assertEqual(
            before_keys, after_keys,
            "a compute's fetch_related changed the shape of the response — anything it "
            "hydrates is now submitted back by the form on the next save",
        )

    async def test_a_line_never_carries_its_parent(self):
        """The specific value that breaks a save if it travels.

        A row that comes back holding its `order` is submitted as a row trying to SET its
        parent, and the save is refused with "Sales Order is required".
        """
        order = await self._order_with_a_line()
        for line in order.lines:
            await line.fetch_related("order", "order__currency")

        payload = await serialize(order, list(self.SPEC))

        for row in payload.get("lines") or []:
            self.assertNotIn(
                "order", row,
                "the line came back carrying its parent; the form will submit it and the "
                "save will refuse it",
            )

    async def test_a_relation_the_view_DOES_ask_for_still_arrives(self):
        """The other half: declaration-shaped means declared things are sent.

        Without this the test above would pass just as well on a serializer that had stopped
        sending relations altogether, which would break every form showing one in a line.
        """
        order = await self._order_with_a_line()

        payload = await serialize(order, self.SPEC + ["lines__product_variant"])

        rows = payload.get("lines") or []
        self.assertTrue(rows, "the fixture must produce a row")
        self.assertIn(
            "product_variant", rows[0],
            "a relation the view declares must still be serialized",
        )
