# SPDX-License-Identifier: Apache-2.0
"""A `related_field` mirror must resolve its path, not damage what it mirrors.

`fetch_related` ends by copying non-stored `related_field` values down from their source
relation — `product_uom_category` from `product_variant__product__uom__category`. Walking
that path has to cope with whatever the path holds, including a record loaded only by
reference. The companion case, where the mirror damaged the value it had just resolved,
is pinned end-to-end in sale_inventory (test_related_field_mirror.py) because it only
arises when the line reaches the mirror through another model's prefetch.

Run with:
    ./fullfinity-server -c config.yaml test --module sales -k partial_record
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestRelatedFieldHydration(TestCase):
    async def setUp(self):
        Company = get_model("Company")
        Contact = get_model("Contact")
        Currency = get_model("Currency")
        Pricelist = get_model("Pricelist")
        Product = get_model("Product")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")

        self.company = await Company.create(name="Related Field Co")
        currency = await Currency.filter().first()
        self.pricelist = await Pricelist.filter(active=True).first() or await Pricelist.create(
            name="RF Default", currency=currency
        )
        self.contact = await Contact.create(name="RF Customer")
        self.product = await Product.create(name="RF Product", track_inventory=True)
        self.variant = await get_model("ProductVariant").filter(product=self.product.id).first()

        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id, company=self.company.id
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="RF Line",
            product_variant=self.variant.id, quantity=1, unit_price=1.0,
        )
        self.order_id = order.id

    async def test_confirming_an_order_leaves_its_lines_company_resolved(self):
        """Confirmation fetches the order's lines — the mirror must not spoil them.

        `action_confirm` reads its lines through the parent, so each line's `order` is
        THIS order instance, whose own `company` is still the bare FK the row was read
        with. Mirroring that raw value wrote the integer over the Company the same call
        had just resolved, leaving every confirmed order's lines reporting their company
        as "not fetched" — and unrepairable, since the mirror runs at the end of every
        `fetch_related`.
        """
        SaleOrder = get_model("SaleOrder")

        order = await SaleOrder.filter(id=self.order_id).bypass_cache().first()
        await order.action_confirm()

        line = order.lines[0]
        self.assertEqual(
            line.company.id, self.company.id,
            "the line's mirrored company must still be the record, not a bare id",
        )

    async def test_a_partial_record_in_the_path_does_not_break_the_fetch(self):
        """A by-reference record mid-path is a dead end, not an error to raise.

        `Model.new` gives relations passed as bare ids a partial stub — the shape every
        form posts. Those refuse attribute reads outright, so walking a path THROUGH one
        (`product_variant__product__uom__category`) has to give up quietly. Reaching for
        the accessor without guarding it turned an ordinary field change on a sale order
        line into a 500.
        """
        SaleOrderLine = get_model("SaleOrderLine")

        line = await SaleOrderLine.new({
            "order": self.order_id,
            "display_type": "Product",
            "description": "RF New Line",
            "product_variant": self.variant.id,
            "quantity": 1,
            "unit_price": 1.0,
        })

        # Must not raise: the path crosses a partial `product`.
        await line.fetch_related("product_variant")
        await line.fetch_related("order")
