# SPDX-License-Identifier: Apache-2.0
"""The client-query access check refuses secrets and hidden rows — not ordinary searches.

A salesperson filtering orders by the customer's name (`contact__name`) walks a relation
into Contact, which they may read; the compiler's per-hop read check must let it through
and still match. Pinned here because the check lives in the engine and this is the most
common relational filter in the product. See core/tests/test_client_query_access.py.
"""

from fullfinity.engine.api.api import fetch_model_data
from fullfinity.engine.base import AccessError, get_model
from fullfinity.engine.testing import TestCase


class ClientRelationalFilterTest(TestCase):
    async def setUp(self):
        user = await self.role_user("sales_user_group")
        Contact = get_model("Contact")
        SaleOrder = get_model("SaleOrder")
        self.customer = (await Contact.create(name="Zq Relational Filter Customer", entity_type="Company"))[0]
        self.order = (
            await SaleOrder.create(contact=self.customer.id, company=user.default_company_id, user=user.id)
        )[0]

    async def test_filter_by_customer_name_still_matches(self):
        async with self.act_as_role("sales_user_group"):
            rows, _ = await fetch_model_data(
                "SaleOrder",
                filter_str="Q(contact__name__icontains='Zq Relational Filter')",
                fields=["id", "name"],
            )
        self.assertEqual({row["id"] for row in rows}, {self.order.id})

    async def test_filter_through_the_customer_into_a_secret_is_refused(self):
        async with self.act_as_role("sales_user_group"):
            with self.assertRaises(AccessError):
                await fetch_model_data(
                    "SaleOrder", filter_str="Q(created_by__reset_token__startswith='a')", counter=True
                )
