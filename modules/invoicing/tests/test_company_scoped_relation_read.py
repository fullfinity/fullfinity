# SPDX-License-Identifier: Apache-2.0
"""A company-scoped relation read without fetching it is the relation, never its stored map.

A company-scoped ManyToOne (a product category's income and expense accounts) stores a
per-company map, `{company: account}`. Read straight off a record it came back as that raw
map: truthy, so `if category.income_account: return category.income_account` handed the
dict on as if it were the account. Invoicing a sales order did exactly that — the invoice
line's account stored as nothing, and posting fell back to the company's default income
account, ignoring the one the category names. No error anywhere.
"""
import uuid

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.testing import TestCase


class TestCompanyScopedRelationRead(TestCase):
    async def test_an_unfetched_company_scoped_relation_is_the_account(self):
        sfx = uuid.uuid4().hex[:6]
        usd = await get_model("Currency").filter(name="USD").first()
        company = await get_model("Company").create(name=f"Scoped Read {sfx}", currency=usd.id)
        account = await get_model("Account").create(name=f"Services {sfx}", code=f"4100-{sfx}", type="Income")
        Category = get_model("ProductCategory")
        with as_company(company.id):
            category = await Category.create(name=f"Services {sfx}")
            await category.update(income_account=account.id)
            category = await Category.filter(id=category.id).first()
            value = category.income_account
            self.assertFalse(isinstance(value, dict), f"read back as the stored map: {value!r}")
            self.assertEqual((await value).id, account.id)
            # The category's account is the one a sale of its products posts to.
            product = await get_model("Product").create(name=f"Consulting {sfx}", category=category.id)
            [answer] = await get_model("Account").product_line_accounts([(product[0], "Sale", company.id)])
            self.assertEqual(answer.id, account.id)
