# SPDX-License-Identifier: Apache-2.0
"""A record may not reference another company's record — including from a line.

An INSERT carries no WHERE clause, so the company filter that governs every read never
touches it. Reads were scoped one call site at a time as bugs were found; this is the check
that closes the class at the write instead.

The line case is the one that matters most and the one no read filter can reach: order and
invoice lines declare `company` as `related_field="order__company"` with no column of their
own, so they are not company-filtered at all. Before this check, a Company B sales order
would carry a line for a Company A product and save without complaint — verified by
experiment, not assumed.
"""

from fullfinity.engine.base import ValidationError, env_ctx, get_model
from fullfinity.engine.testing import TestCase


class CrossCompanyReferenceTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        Company = get_model("Company")
        Currency = get_model("Currency")
        Contact = get_model("Contact")
        Product = get_model("Product")

        cls.usd = await Currency.filter(name="USD").first()
        cls.co_a = await Company.create(name="XRef Co A", currency=cls.usd)
        cls.co_b = await Company.create(name="XRef Co B", currency=cls.usd)

        # A product deliberately restricted to company A — still possible, just no longer
        # the accidental default.
        product = await Product.create(
            name="XRef Product A", track_inventory=False, company=cls.co_a
        )
        cls.product_a = product[0] if hasattr(product, "__getitem__") else product
        cls.variant_a = await get_model("ProductVariant").filter(
            product=cls.product_a.id
        ).first()

        # A shared product — the ordinary case.
        shared = await Product.create(name="XRef Shared", track_inventory=False)
        cls.product_shared = shared[0] if hasattr(shared, "__getitem__") else shared
        cls.variant_shared = await get_model("ProductVariant").filter(
            product=cls.product_shared.id
        ).first()

        customer = await Contact.create(name="XRef Customer", is_customer=True)
        cls.customer = customer[0] if hasattr(customer, "__getitem__") else customer

    async def _order_for(self, company):
        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.create(contact=self.customer.id, company=company)
        return order[0] if hasattr(order, "__getitem__") else order

    async def test_line_cannot_reference_another_companys_product(self):
        """THE case: company B's order, company A's product, refused at the write.

        The line has no company column — it resolves through `order__company` — so this is
        reachable only by following the declared path on both sides.
        """
        SaleOrderLine = get_model("SaleOrderLine")
        env = env_ctx.get()
        original = env.active_company_ids

        raised = None
        try:
            env.active_company_ids = [self.co_b.id]
            order = await self._order_for(self.co_b)
            try:
                await SaleOrderLine.create(
                    order=order.id,
                    product_variant=self.variant_a.id,
                    quantity=1,
                    display_type="Product",
                    description="XRef Product A",
                )
            except ValidationError as e:
                raised = e
        finally:
            env.active_company_ids = original

        assert raised is not None, (
            "a line on company B's order must not be allowed to reference company A's "
            "product — nothing else in the system catches this, since lines have no "
            "company column to filter on"
        )
        assert "XRef Co A" in str(raised) and "XRef Co B" in str(raised), (
            f"the error must name both companies to be actionable; got: {raised}"
        )

    async def test_line_may_reference_a_shared_product(self):
        """The ordinary case must stay unobstructed."""
        SaleOrderLine = get_model("SaleOrderLine")
        env = env_ctx.get()
        original = env.active_company_ids
        try:
            env.active_company_ids = [self.co_b.id]
            order = await self._order_for(self.co_b)
            line = await SaleOrderLine.create(
                order=order.id,
                product_variant=self.variant_shared.id,
                quantity=1,
                display_type="Product",
                description="XRef Shared",
            )
            line = line[0] if hasattr(line, "__getitem__") else line
        finally:
            env.active_company_ids = original

        assert line.id, "a shared product must be usable by any company"

    async def test_line_may_reference_its_own_companys_product(self):
        SaleOrderLine = get_model("SaleOrderLine")
        env = env_ctx.get()
        original = env.active_company_ids
        try:
            env.active_company_ids = [self.co_a.id]
            order = await self._order_for(self.co_a)
            line = await SaleOrderLine.create(
                order=order.id,
                product_variant=self.variant_a.id,
                quantity=1,
                display_type="Product",
                description="XRef Product A",
            )
            line = line[0] if hasattr(line, "__getitem__") else line
        finally:
            env.active_company_ids = original

        assert line.id, "a company must be able to use its own restricted product"


class CrossCompanyManyToManyTest(TestCase):
    """The same rule for a to-many link. It used to cover ManyToOne only, so a company B
    line could carry company A's taxes and save without complaint."""

    _order_for = CrossCompanyReferenceTest._order_for

    @classmethod
    async def setUpClass(cls):
        await CrossCompanyReferenceTest.setUpClass.__func__(cls)
        # Restricted to company A — a shared record adopted by one company.
        tax = await get_model("Tax").create(
            name="XRef Tax A", rate=10.0, applies_on="Both", companies=[["link", [cls.co_a.id]]]
        )
        cls.tax_a = tax[0]

    async def _line(self, company):
        order = await self._order_for(company)
        line = await get_model("SaleOrderLine").create(
            order=order.id,
            product_variant=self.variant_shared.id,
            quantity=1,
            display_type="Product",
            description="XRef Shared",
        )
        return line[0]

    async def _as(self, company, coroutine_fn):
        env = env_ctx.get()
        original = env.active_company_ids
        env.active_company_ids = [company.id]
        try:
            return await coroutine_fn()
        finally:
            env.active_company_ids = original

    async def test_linking_another_companys_record_on_create_is_refused(self):
        async def run():
            order = await self._order_for(self.co_b)
            await get_model("SaleOrderLine").create(
                order=order.id,
                product_variant=self.variant_shared.id,
                quantity=1,
                display_type="Product",
                description="XRef Shared",
                taxes=[["link", [self.tax_a.id]]],
            )

        with self.assertRaises(ValidationError) as caught:
            await self._as(self.co_b, run)
        self.assertIn("XRef Co A", str(caught.exception))

    async def test_linking_another_companys_record_on_update_is_refused(self):
        async def run():
            line = await self._line(self.co_b)
            await line.update(taxes=[["set", [self.tax_a.id]]])

        with self.assertRaises(ValidationError):
            await self._as(self.co_b, run)

    async def test_linking_its_own_companys_record_is_allowed(self):
        async def run():
            line = await self._line(self.co_a)
            await line.update(taxes=[["link", [self.tax_a.id]]])
            await line.fetch_related("taxes")
            return [t.id for t in line.taxes]

        self.assertEqual(await self._as(self.co_a, run), [self.tax_a.id])

    async def test_a_shared_record_links_from_any_company(self):
        """No companies on the tax: shared, usable by every company."""
        shared = (await get_model("Tax").create(name="XRef Tax Shared", rate=5.0, applies_on="Both"))[0]

        async def run():
            line = await self._line(self.co_b)
            await line.update(taxes=[["link", [shared.id]]])
            await line.fetch_related("taxes")
            return [t.id for t in line.taxes]

        self.assertEqual(await self._as(self.co_b, run), [shared.id])

    async def test_a_record_adopted_by_both_companies_links_from_either(self):
        both = (
            await get_model("Tax").create(
                name="XRef Tax AB", rate=5.0, applies_on="Both",
                companies=[["link", [self.co_a.id, self.co_b.id]]],
            )
        )[0]

        async def run():
            line = await self._line(self.co_b)
            await line.update(taxes=[["link", [both.id]]])
            await line.fetch_related("taxes")
            return [t.id for t in line.taxes]

        self.assertEqual(await self._as(self.co_b, run), [both.id])
