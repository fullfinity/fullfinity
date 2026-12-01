# SPDX-License-Identifier: Apache-2.0
"""Changing a purchase order's vendor carries its lines across.

A vendor IS the price list on a purchase order: the line's price comes from that vendor's
entry for the product, and the vendor also sets the order's currency. So switching one and
leaving the lines alone keeps the previous vendor's prices — and because
`PurchaseOrderLine.currency` follows `order__currency`, they are immediately relabelled in
the new vendor's currency. The same numbers, asserting a different amount, inherited by the
order total, its taxes and the bill raised from it.

Run with:
    ./fullfinity-server -c config.yaml test --module purchase -k test_vendor_reprice
"""

from datetime import date

from fullfinity.engine.base import get_model, get_user_company
from fullfinity.engine.testing import TestCase


class VendorRepriceTest(TestCase):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Contact = get_model("Contact")
        Product = get_model("Product")
        ProductVendor = get_model("ProductVendor")

        cls.company = await get_user_company(None)
        cls.cheap = (await Contact.create(name="Cheap Supplies Ltd", is_vendor=True))[0]
        cls.dear = (await Contact.create(name="Premium Supplies Ltd", is_vendor=True))[0]

        cls.product = (await Product.create(
            name="Reprice Probe Part", purchase_allowed=True, track_inventory=False
        ))[0]
        cls.variant = await get_model("ProductVariant").filter(product=cls.product.id).first()

        # The same part, priced differently by each vendor — which is the whole point of a
        # vendor price list, and the reason a change of vendor cannot leave prices behind.
        await ProductVendor.create(product=cls.product.id, vendor=cls.cheap.id, price=10.0)
        await ProductVendor.create(product=cls.product.id, vendor=cls.dear.id, price=25.0)

    async def _order(self, vendor, **line_vals):
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        order = await PurchaseOrder.create(vendor=vendor.id, company=self.company.id)
        vals = {
            "order": order.id,
            "display_type": "Product",
            "description": "Reprice Probe Part",
            "product_variant": self.variant.id,
            "quantity": 3.0,
            "unit_price": 10.0,
        }
        vals.update(line_vals)
        line = (await PurchaseOrderLine.create(**vals))[0]
        return order, line

    async def _reload(self, line):
        return await get_model("PurchaseOrderLine").filter(id=line.id).first()

    async def test_switching_vendor_reprices_the_lines(self):
        order, line = await self._order(self.cheap)
        self.assertEqual(line.unit_price, 10.0)

        await order.update(vendor=self.dear.id)

        line = await self._reload(line)
        self.assertEqual(
            line.unit_price, 25.0,
            "the line should carry the new vendor's price — the old one relabelled is the bug",
        )

    async def test_the_order_total_follows_the_repriced_lines(self):
        order, line = await self._order(self.cheap)

        await order.update(vendor=self.dear.id)

        reloaded = await get_model("PurchaseOrder").filter(id=order.id).first()
        self.assertEqual(
            reloaded.subtotal, 75.0,
            "3 x 25 — a total still counting the old price is the same bug one level up",
        )

    async def test_resubmitting_the_same_vendor_leaves_a_negotiated_price_alone(self):
        """The form re-sends `vendor` on every save; only a real move reprices."""
        order, line = await self._order(self.cheap)
        await line.update(unit_price=7.5)   # a figure the buyer negotiated by hand

        await order.update(vendor=self.cheap.id, terms_conditions="unrelated edit")

        line = await self._reload(line)
        self.assertEqual(
            line.unit_price, 7.5,
            "an unchanged vendor overwrote a hand-negotiated price",
        )

    async def test_sections_and_notes_are_left_alone(self):
        order, _line = await self._order(self.cheap)
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        note = (await PurchaseOrderLine.create(
            order=order.id, display_type="Note", description="Deliver to dock 3",
            quantity=0.0, unit_price=0.0,
        ))[0]

        await order.update(vendor=self.dear.id)

        note = await self._reload(note)
        self.assertEqual(note.unit_price, 0.0, "a note carries no price to re-source")
