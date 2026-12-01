# SPDX-License-Identifier: Apache-2.0
"""What it costs to change one field on a quote that already has many lines.

Every edit on an order form posts the WHOLE record back — each line expanded, and
each line's relations expanded inside it — and the server rebuilds all of it in
memory before it can run the effect. So the work scales with the line count on a
form where the user is doing nothing but typing, and it is paid again on every
field they touch.

That is invisible in a correctness test (the effect answers the same however many
queries it took) and invisible on an idle machine. It is very visible on a loaded
one: a thirty-line quote used to issue a query per line to rebuild the lines, plus
one per line to reprice them, and the request is otherwise mostly CPU.

Ceilings have headroom on purpose — adding a field to SaleOrder or SaleOrderLine
legitimately moves the count. They are set to catch a return to per-line cost, so
they are deliberately far below thirty.
"""

import uuid

from fullfinity.engine.Q import Q
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestFormEffectCost(TestCase):
    """The UI-effect path over a quote with many lines."""

    LINES = 30

    @classmethod
    async def setUpClass(cls):
        Currency = get_model("Currency")
        Company = get_model("Company")
        Contact = get_model("Contact")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductCategory = get_model("ProductCategory")
        Pricelist = get_model("Pricelist")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Tax = get_model("Tax")

        unique = uuid.uuid4().hex[:6]
        usd = await Currency.filter(name="USD").first()
        cls.company = await Company.create(name=f"Effect Cost Co {unique}", currency=usd.id)
        cls.customer = await Contact.create(
            name=f"Effect Cost Customer {unique}", entity_type="Company", is_customer=True
        )
        category = await ProductCategory.create(name=f"Effect Cost Category {unique}")

        variants = []
        for index in range(8):
            product = await Product.create(
                name=f"Effect Cost P{index} {unique}",
                default_code=f"EC{index}{unique}",
                sale_price=100.0 + index,
                cost_price=50.0 + index,
                category=category.id,
                sale_allowed=True,
            )
            variants.append(await ProductVariant.filter(product=product.id).first())

        cls.pricelist = (
            await Pricelist.filter(company=cls.company.id, active=True)
            .order_by("sequence ASC")
            .first()
        )
        if not cls.pricelist:
            cls.pricelist = await Pricelist.create(
                name=f"Effect Cost Pricelist {unique}",
                currency=usd.id,
                company=cls.company.id,
                sequence=1,
            )

        # Every line carries tax, because that is the shape that hurts: the SAME tax is
        # posted back on each of thirty lines, and a tax has to load its distribution
        # before it can be computed. Without tax on the fixture, one tax read per line
        # goes unnoticed here and is paid on every real order.
        cls.tax = await Tax.filter(Q(applies_on="Sale") | Q(applies_on="Both")).first()
        if not cls.tax:
            cls.tax = await Tax.create(name=f"Effect Cost Tax {unique}", rate=15.0, applies_on="Both")

        order = await SaleOrder.create(
            contact=cls.customer, company=cls.company, pricelist=cls.pricelist
        )
        for index in range(cls.LINES):
            line = await SaleOrderLine.create(
                order=order.id,
                display_type="Product",
                description=f"Line {index}",
                product_variant=variants[index % len(variants)].id,
                quantity=1 + (index % 3),
                unit_price=100.0 + index,
            )
            await line.update(taxes=[["link", [cls.tax.id]]])
        cls.order_id = order.id

    async def _posted_form_values(self):
        """The payload the browser posts back — the record as its form holds it.

        Built the way the form gets it (`/api/fetch` over the form view's own field
        list), so the relations arrive expanded exactly as they do in the browser.
        """
        from fullfinity.engine.action_builder import process_views
        from fullfinity.engine.api.api import build_record_payload
        from fullfinity.engine.reports import convert_to_serializable, to_dict

        UiView = get_model("UiView")
        view = (
            await UiView.filter(model="SaleOrder", type="Form")
            .order_by("priority ASC", "id ASC")
            .first()
        )
        _arch, fields = await process_views(view.arch, view_model="SaleOrder", view_type="Form")
        payload = await build_record_payload("SaleOrder", self.order_id, list(fields))
        values = convert_to_serializable(to_dict(payload))
        values.pop("_updatable", None)
        values["id"] = self.order_id
        return values

    async def test_rebuilding_the_form_record_is_not_per_line(self):
        """Hydrating the posted record must not cost a query per row.

        Each line arrives with its parent order, the customer, the salesperson, the
        currency and the unit expanded inside it — the same rows, thirty times over.
        """
        values = await self._posted_form_values()
        SaleOrder = get_model("SaleOrder")

        async with self.count_queries() as statements:
            await SaleOrder.new(dict(values), None, ctx={})

        # One read per distinct relation target the payload names, not one per row. A
        # full install gives SaleOrder and its lines more relations than a lean one, so
        # the ceiling has room for those — what it must never have room for is thirty.
        self.assertLessEqual(
            len(statements),
            24,
            f"rebuilding a {self.LINES}-line order issued {len(statements)} queries:\n  "
            + "\n  ".join(statements),
        )

    async def test_switching_the_pricelist_is_not_per_line(self):
        """Repricing reads what a price is made of once, not once per line."""
        values = await self._posted_form_values()
        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.new(dict(values), None, ctx={})

        async with self.count_queries() as statements:
            await order.trigger_ui_effects("pricelist")

        self.assertLessEqual(
            len(statements),
            20,
            f"switching the pricelist on a {self.LINES}-line order issued "
            f"{len(statements)} queries:\n  " + "\n  ".join(statements),
        )

    async def test_no_row_is_read_once_per_line(self):
        """No single statement may run more than a handful of times.

        A count that tracks the line count is the shape this guards: the same read
        repeated per row, which stays correct and gets slower with every line the
        customer adds.
        """
        values = await self._posted_form_values()
        SaleOrder = get_model("SaleOrder")

        async with self.count_queries() as statements:
            order = await SaleOrder.new(dict(values), None, ctx={})
            await order.trigger_ui_effects("pricelist")

        repeated = {}
        for statement in statements:
            repeated[statement] = repeated.get(statement, 0) + 1
        worst = sorted(repeated.items(), key=lambda kv: kv[1], reverse=True)[:5]

        self.assertLessEqual(
            max([count for _, count in worst], default=0),
            4,
            f"a statement ran once per line on a {self.LINES}-line order:\n  "
            + "\n  ".join(f"x{count}  {statement[:150]}" for statement, count in worst),
        )
