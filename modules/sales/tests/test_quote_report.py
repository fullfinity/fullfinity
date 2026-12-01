# SPDX-License-Identifier: Apache-2.0
"""The printed quote says each line once, and its totals add up.

Found on a quote an assistant produced through MCP:

* The line printed the product's name in bold and then the description under it — which
  opens with that same name, so the PDF said it twice.
* Subtotal $1,282.50, Discount −$67.50, Total $1,282.50. The subtotal is already net of
  the line's 5% (shown in its Disc % column); subtracting the order's total discount took
  it off a second time on paper while the total, correctly, did not.
"""

import re
import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.jinja_filters import line_text
from fullfinity.engine.reports import generate_pdf_bytes
from fullfinity.engine.testing import TestCase


class TestLineText(TestCase):
    async def test_a_description_that_opens_with_the_product_heads_itself(self):
        self.assertEqual(
            line_text("[D-1] Desk (Bamboo)\nSolid top", "[D-1] Desk (Bamboo)"),
            ("[D-1] Desk (Bamboo)", "Solid top"),
        )

    async def test_options_on_the_first_line_stay_in_the_heading(self):
        self.assertEqual(
            line_text("[B-1] Bottle, Sport Cap", "[B-1] Bottle"), ("[B-1] Bottle, Sport Cap", "")
        )

    async def test_a_description_written_over_keeps_the_name_above_it(self):
        self.assertEqual(line_text("As quoted on the call", "[D-1] Desk"), ("[D-1] Desk", "As quoted on the call"))

    async def test_no_product(self):
        self.assertEqual(line_text("Freight\nTo site", None), ("Freight", "To site"))
        self.assertEqual(line_text("", None), ("-", ""))


class TestTheQuoteReport(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        unique = uuid.uuid4().hex[:6]
        cls.name = f"Report Desk {unique}"
        cls.customer = await get_model("Contact").create(
            name=f"Report Customer {unique}", entity_type="Company"
        )
        product = await get_model("Product").create(
            name=cls.name, sale_price=450.0, sale_allowed=True, track_inventory=False,
        )
        cls.variant = await get_model("ProductVariant").filter(product=product.id).first()

    async def _html(self, **order_vals):
        order = await get_model("SaleOrder").create(
            contact=self.customer.id,
            lines=[["create", {"product_variant": self.variant.id, "quantity": 3, "discount": 5.0}]],
            **order_vals,
        )
        report = await get_model("ReportAction").filter(identifier="sale_order_print").first()
        await report.update(report_type="HTML")  # inspect the HTML directly; rolled back
        content, _fn, _mt = await generate_pdf_bytes(
            report_id=report.id, model="SaleOrder", instance_ids=[order[0].id]
        )
        order = await get_model("SaleOrder").filter(id=order[0].id).first()
        return content.decode(), order

    def _row(self, html, anchor):
        match = re.search(rf'data-anchor="{anchor}".*?</div>', html, re.S)
        return match.group(0) if match else None

    async def test_the_line_names_its_product_once(self):
        html, _order = await self._html()
        self.assertEqual(html.count(self.name), 1, "the product's name printed more than once")

    async def test_a_line_discount_is_not_subtracted_again(self):
        html, order = await self._html()
        self.assertEqual(order.subtotal, 1282.5)
        self.assertEqual(order.total, 1282.5)
        self.assertIsNone(
            self._row(html, "so_total_discount"),
            "the line's discount is inside the subtotal already",
        )

    async def test_an_order_discount_is_shown_and_adds_up(self):
        html, order = await self._html(global_discount=10.0, global_discount_type="Percentage")
        discount = self._row(html, "so_total_discount")
        self.assertIsNotNone(discount, "a discount taken after the subtotal is printed")
        taken = round(order.subtotal + order.total_tax - order.total, 2)
        self.assertGreater(taken, 0)
        self.assertIn(f"{taken:,.2f}", discount)
