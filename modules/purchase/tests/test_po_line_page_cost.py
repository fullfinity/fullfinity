# SPDX-License-Identifier: Apache-2.0
"""What deriving a page of purchase lines costs.

A line's description, unit, agreement, taxes and price are derived from its product on every
path (`compute_from_product`, `compute_description`, `compute_unit_price`). The computes are
handed the whole page, so a 500-line import must not pay a vendor-price lookup, an agreement
lookup and a tax lookup for EACH line — which is what the form effect they replaced did, one
line at a time, and what they did at first.
"""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestDerivingAPageOfLines(TestCase):
    PRODUCTS = 6

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        unique = uuid.uuid4().hex[:6]
        cls.vendor = await get_model("Contact").create(
            name=f"Page Cost Vendor {unique}", is_vendor=True, entity_type="Company"
        )
        cls.variants = []
        for index in range(cls.PRODUCTS):
            product = await get_model("Product").create(
                name=f"Page Cost Part {unique} {index}", purchase_allowed=True,
                track_inventory=False, cost_price=10.0 + index,
            )
            await get_model("ProductVendor").create(
                product=product.id, vendor=cls.vendor.id, price=20.0 + index, min_qty=0,
            )
            cls.variants.append(
                await get_model("ProductVariant").filter(product=product.id).first()
            )

    async def _order(self, lines: int):
        commands = [
            ["create", {"product_variant": self.variants[i % self.PRODUCTS].id, "quantity": 1 + i}]
            for i in range(lines)
        ]
        async with self.count_queries() as statements:
            order = await get_model("PurchaseOrder").create(vendor=self.vendor.id, lines=commands)
            await get_model("PurchaseOrder").flush()
        return order[0], statements

    async def test_every_line_is_priced_from_its_vendor_entry(self):
        order, _ = await self._order(12)
        lines = await get_model("PurchaseOrderLine").filter(order=order.id).order_by("id ASC").all()
        for index, line in enumerate(lines):
            self.assertEqual(line.unit_price, 20.0 + index % self.PRODUCTS, line.description)

    async def test_thirty_lines_cost_about_what_one_does(self):
        _, one = await self._order(1)
        _, thirty = await self._order(30)
        extra = len(thirty) - len(one)
        # Measured at 23 for 29 more lines once the lookups went page-wide (226 before: a
        # vendor-price, agreement and order read per line, three computes over). A ceiling
        # with headroom (see TestCase.count_queries): it catches a lookup per line coming back.
        self.assertLessEqual(extra, 45, "\n".join(thirty))
