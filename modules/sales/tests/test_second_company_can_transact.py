# SPDX-License-Identifier: Apache-2.0
"""A second company must be able to do business with the group's customers.

`Contact.company` and `Product.company` used to default to the creating user's company, so
master data was silently private to whoever created it. On a multi-company database the
effect was that the second company had no customers and no products of its own — and since
a document may only reference records of its own company or company-less ones, it could not
transact at all without duplicating the entire customer list.

Master data now defaults to blank, which means shared. Restricting a customer or product to
one company is still possible; it just has to be deliberate.

Note this fixes NEW records only. Rows written before the change keep the company they were
stamped with, because a stamped-by-default row is indistinguishable from one somebody
restricted on purpose, and widening those silently would be the worse mistake.
"""

from fullfinity.engine.base import env_ctx, get_model
from fullfinity.engine.testing import TestCase


class SecondCompanyCanTransactTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        Company = get_model("Company")
        Currency = get_model("Currency")
        cls.usd = await Currency.filter(name="USD").first()
        cls.co_a = await Company.create(name="Transact Co A", currency=cls.usd)
        cls.co_b = await Company.create(name="Transact Co B", currency=cls.usd)

    async def test_master_data_created_in_one_company_is_shared(self):
        Contact = get_model("Contact")
        Product = get_model("Product")
        env = env_ctx.get()

        original = env.active_company_ids
        try:
            # Created while working in company A.
            env.active_company_ids = [self.co_a.id]
            customer = await Contact.create(name="Transact Customer", is_customer=True)
            customer = customer[0] if hasattr(customer, "__getitem__") else customer
            product = await Product.create(
                name="Transact Product", track_inventory=False
            )
            product = product[0] if hasattr(product, "__getitem__") else product
        finally:
            env.active_company_ids = original

        assert customer.company_id is None, (
            f"a customer must not be stamped with its creator's company (got "
            f"{customer.company_id}) — that is what leaves a second company with no "
            f"customers at all"
        )
        assert product.company_id is None, (
            f"a product must not be stamped with its creator's company (got "
            f"{product.company_id})"
        )

    async def test_second_company_can_sell_to_a_shared_customer(self):
        """The end-to-end point of the change."""
        Contact = get_model("Contact")
        Product = get_model("Product")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        env = env_ctx.get()

        original = env.active_company_ids
        try:
            env.active_company_ids = [self.co_a.id]
            customer = await Contact.create(name="Shared Customer", is_customer=True)
            customer = customer[0] if hasattr(customer, "__getitem__") else customer
            product = await Product.create(name="Shared Product", track_inventory=False)
            product = product[0] if hasattr(product, "__getitem__") else product
            variant = await get_model("ProductVariant").filter(product=product.id).first()

            # Now trade as company B, using the same master data.
            env.active_company_ids = [self.co_b.id]
            visible = await Contact.filter(id=customer.id).first()
            assert visible is not None, (
                "a shared customer must be visible to the group's other companies"
            )

            order = await SaleOrder.create(contact=customer.id, company=self.co_b)
            order = order[0] if hasattr(order, "__getitem__") else order
            line = await SaleOrderLine.create(
                order=order.id,
                product_variant=variant.id,
                quantity=2,
                display_type="Product",
                description="Shared Product",
            )
            line = line[0] if hasattr(line, "__getitem__") else line
        finally:
            env.active_company_ids = original

        assert order.id and line.id, (
            "the second company must be able to raise an order for a shared customer "
            "using a shared product"
        )
