# SPDX-License-Identifier: Apache-2.0
"""A landed-cost line takes its name and account from its cost product on every path.

Picking freight or duty used to name the line and pick its account only on the form. A line
created through the API, an import or an assistant was refused for want of a description, or
posted without the account it is credited to. Both are editable computes now.

Run:
    ./fullfinity-server -c config.yaml test --module landed_cost -k test_cost_line_derives
"""

import uuid

from fullfinity.engine.base import Q, as_company, get_model, get_user_company
from fullfinity.engine.testing import TestCase


class LandedCostLineDerivesTest(TestCase):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        tag = uuid.uuid4().hex[:6]
        cls.company = await get_user_company(None)
        await cls.company.fetch_related("currency")
        Account = get_model("Account")
        cls.expense = await Account.resolve_role("default_expense", company_id=cls.company.id)
        cls.other_account = await Account.filter(Q(id__neq=cls.expense.id)).order_by("id ASC").first()
        category = (await get_model("ProductCategory").create(
            name=f"Landed Charges {tag}", expense_account=cls.expense.id,
        ))[0]
        Product = get_model("Product")
        cls.freight = (await Product.create(
            name=f"Freight {tag}", track_inventory=False, category=category.id,
        ))[0]
        cls.duty = (await Product.create(
            name=f"Duty {tag}", track_inventory=False, category=category.id,
        ))[0]

    async def _landed_cost(self):
        return (await get_model("LandedCost").create(
            company=self.company.id, currency=self.company.currency.id,
        ))[0]

    async def test_an_api_line_is_named_and_accounted_by_its_product(self):
        Line = get_model("LandedCostLine")
        landed_cost = await self._landed_cost()
        line = (await Line.create(
            landed_cost=landed_cost.id, product=self.freight.id, amount=40.0,
        ))[0]
        line = await Line.filter(id=line.id).first()
        self.assertEqual(line.description, self.freight.name, "it used to be refused")
        self.assertEqual(line.account_id, self.expense.id)

    async def test_what_the_caller_gives_stands_until_the_product_changes(self):
        if self.other_account is None:
            self.skipTest("the company has only one account")
        Line = get_model("LandedCostLine")
        landed_cost = await self._landed_cost()
        line = (await Line.create(
            landed_cost=landed_cost.id, product=self.freight.id, amount=40.0,
            description="Sea freight, Rotterdam", account=self.other_account.id,
        ))[0]
        await line.update(amount=45.0)
        line = await Line.filter(id=line.id).first()
        self.assertEqual(line.description, "Sea freight, Rotterdam")
        self.assertEqual(line.account_id, self.other_account.id)

        await line.update(product=self.duty.id)
        line = await Line.filter(id=line.id).first()
        self.assertEqual(line.description, self.duty.name)
        self.assertEqual(line.account_id, self.expense.id)

    async def test_the_form_derives_the_same_line_and_clearing_empties_it(self):
        Line = get_model("LandedCostLine")
        landed_cost = await self._landed_cost()
        on_form = await Line.new({"landed_cost": landed_cost.id, "product": self.freight.id}, False)
        on_form, changed = await on_form.trigger_ui_effects("product")
        self.assertEqual(on_form.description, self.freight.name)
        self.assertEqual(on_form.account.id, self.expense.id)
        self.assertIn("description", changed)
        self.assertIn("account", changed)

        line = (await Line.create(landed_cost=landed_cost.id, product=self.freight.id))[0]
        on_form = await Line.new({"id": line.id, "product": None}, False)
        on_form, _changed = await on_form.trigger_ui_effects("product")
        self.assertFalse(on_form.description)
        self.assertIsNone(on_form.account)

    async def test_the_account_is_the_landed_costs_companys(self):
        """The category's expense account is company-scoped. A line takes the account its
        LANDED COST's company set — not the one the user happens to be acting for — and a
        page holding lines of two companies gets each its own, in one compute."""
        tag = uuid.uuid4().hex[:6]
        Account = get_model("Account")
        here = self.company
        other = (await get_model("Company").create(
            name=f"LC Other {tag}", currency=here.currency.id,
        ))[0]
        mine = await Account.create(name=f"LC Freight A {tag}", code=f"LA{tag}", type="Expense")
        theirs = await Account.create(name=f"LC Freight B {tag}", code=f"LB{tag}", type="Expense")
        await mine.update(companies=[["link", here.id]])
        await theirs.update(companies=[["link", other.id]])

        category = (await get_model("ProductCategory").create(name=f"LC Split {tag}"))[0]
        for company, account in ((here, mine), (other, theirs)):
            with as_company(company.id):
                scoped = await get_model("ProductCategory").filter(id=category.id).first()
                await scoped.update(expense_account=account.id)
        freight = (await get_model("Product").create(
            name=f"LC Split Freight {tag}", track_inventory=False, category=category.id,
        ))[0]

        LandedCost = get_model("LandedCost")
        ours = (await LandedCost.create(company=here.id, currency=here.currency.id))[0]
        foreign = (await LandedCost.create(company=other.id, currency=here.currency.id))[0]

        Line = get_model("LandedCostLine")
        lines = await Line.create([
            {"landed_cost": ours.id, "product": freight.id, "amount": 10.0},
            {"landed_cost": foreign.id, "product": freight.id, "amount": 20.0},
        ])
        by_cost = {
            line.landed_cost_id: line.account_id
            for line in await Line.filter(id__in=[line.id for line in lines]).all()
        }
        self.assertEqual(by_cost[ours.id], mine.id)
        self.assertEqual(by_cost[foreign.id], theirs.id, "it took the user's company's account")
