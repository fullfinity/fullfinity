# SPDX-License-Identifier: Apache-2.0
"""What it costs to open a blank order line.

Clicking "Add line" on an order posts to the UI-effect endpoint, which builds ONE
unsaved in-memory line: defaults, then the effects those defaults trigger. It reads
no line data, because there is no line yet.

That work is invisible in a correctness test — the line comes back right however many
queries it took — and invisible on an idle machine, where the difference is tens of
milliseconds. It is very visible on a loaded one: the request is mostly CPU, a worker
runs one at a time, and a second click queues behind the first. This pins the cost so
a regression fails here rather than in someone's form.

The ceilings have headroom on purpose (see ``count_queries``): adding a field to
SaleOrder or SaleOrderLine legitimately moves the count. They are set to catch a
doubling, which is what the graph-walking regressions look like.
"""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestNewLineCost(TestCase):
    """Cost of the ``init_mode`` UI-effect call behind the Add-line button.

    Fixtures are built here rather than borrowed from ``test_sales`` — the runner
    loads each test file standalone, with no package context, so a test file cannot
    import a sibling.
    """

    @classmethod
    async def setUpClass(cls):
        Currency = get_model("Currency")
        Company = get_model("Company")
        Contact = get_model("Contact")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductCategory = get_model("ProductCategory")
        Pricelist = get_model("Pricelist")

        unique = uuid.uuid4().hex[:6]
        cls.usd = await Currency.filter(name="USD").first()
        cls.company = await Company.create(name=f"Line Cost Co {unique}", currency=cls.usd.id)
        cls.customer = await Contact.create(
            name=f"Line Cost Customer {unique}", entity_type="Company", is_customer=True
        )
        cls.category = await ProductCategory.create(name=f"Line Cost Category {unique}")

        cls.variants = []
        for label, price in (("A", 100.0), ("B", 200.0)):
            product = await Product.create(
                name=f"Line Cost {label} {unique}",
                default_code=f"LC{label}{unique}",
                sale_price=price,
                cost_price=price / 2,
                category=cls.category.id,
                sale_allowed=True,
            )
            cls.variants.append(await ProductVariant.filter(product=product.id).first())

        # A company's default pricelist is created with the company; fall back for the
        # case where sales configuration has not seeded one.
        cls.pricelist = (
            await Pricelist.filter(company=cls.company.id, active=True)
            .order_by("sequence ASC")
            .first()
        )
        if not cls.pricelist:
            cls.pricelist = await Pricelist.create(
                name=f"Line Cost Pricelist {unique}",
                currency=cls.usd.id,
                company=cls.company.id,
                sequence=1,
            )

    async def _existing_order(self):
        """An order that already has lines — a blank line is added to a real quote,
        never to an empty one, and the cost of the parent's rollups scales with them."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")

        order = await SaleOrder.create(
            contact=self.customer,
            company=self.company,
            pricelist=self.pricelist,
        )
        for variant, quantity, price in zip(self.variants, (2, 1), (100.0, 200.0)):
            await SaleOrderLine.create(
                order=order.id,
                display_type="Product",
                description="Existing line",
                product_variant=variant.id,
                quantity=quantity,
                unit_price=price,
            )
        return await SaleOrder.filter(id=order.id).first()

    async def _open_blank_line(self, order):
        """Exactly what ``perform_ui_effect`` does for a new row, and nothing else."""
        SaleOrderLine = get_model("SaleOrderLine")
        line = await SaleOrderLine.new({}, True, ctx={"default_order": order.id})
        changed = set()
        triggers = {entry["dependency"] for entry in line._ui_effect_fields}
        for field_name in list(line._data.keys()):
            if field_name in triggers and line._data.get(field_name) is not None:
                line, changed = await line.trigger_ui_effects(field_name, changed)
        return line

    async def test_blank_line_does_not_walk_the_order_graph(self):
        """A line with no product must not pull in the order's rollups.

        The parent is resolved here from ``ctx["default_order"]``. Resolved as a
        top-level read it hydrates every non-stored computed field on SaleOrder —
        down payments, invoice lines, transfers, returns, attachments — none of which
        a blank line can possibly need. Posted through ``vals`` instead, the same
        parent arrives as a relation target with only its label computed. The two
        doors must cost the same.
        """
        order = await self._existing_order()

        async with self.count_queries() as statements:
            line = await self._open_blank_line(order)

        self.assertIsNotNone(line)
        self.assertEqual(
            line.order_id,
            order.id,
            "the new line must still come back attached to its parent order",
        )
        self.assertLessEqual(
            len(statements),
            22,
            f"opening a blank line issued {len(statements)} queries:\n  "
            + "\n  ".join(statements),
        )

    async def test_blank_line_does_not_refetch_the_same_row(self):
        """No row may be loaded more than twice while opening one blank line.

        Relation targets resolve through a shared loader, so the same contact,
        currency or pricelist reached by two different paths is one row and should
        cost one query. Repeats here mean the loader is rebuilding a page it already
        had — the count grows with how interconnected the order is, which is the
        shape that hurts most on real data.
        """
        order = await self._existing_order()

        async with self.count_queries() as statements:
            await self._open_blank_line(order)

        repeated = {}
        for statement in statements:
            if statement.startswith("SELECT"):
                repeated[statement] = repeated.get(statement, 0) + 1
        worst = sorted(repeated.items(), key=lambda kv: kv[1], reverse=True)[:5]

        self.assertLessEqual(
            max([count for _, count in worst], default=0),
            2,
            "the same query ran repeatedly while opening one blank line:\n  "
            + "\n  ".join(f"x{count}  {statement[:140]}" for statement, count in worst),
        )

    async def test_line_with_a_product_stays_bounded(self):
        """The product effect is where real work belongs — it still has a ceiling.

        Picking a product legitimately reads the variant, its price and its taxes.
        This is the one call in the flow that SHOULD query; the assertion guards the
        graph walking around it, not the pricing itself.
        """
        order = await self._existing_order()
        line = await self._open_blank_line(order)

        async with self.count_queries() as statements:
            line.product_variant = self.variants[0]
            line, _ = await line.trigger_ui_effects("product_variant")

        self.assertEqual(line.unit_price, 100.0, "the product's sale price must be applied")
        self.assertLessEqual(
            len(statements),
            30,
            f"selecting a product issued {len(statements)} queries:\n  "
            + "\n  ".join(statements),
        )
