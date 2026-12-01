# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A plan line, a subscription line and a subscription derive what the form would, on
every path.

They used to be filled by form effects alone (taxes on a subscription line had a create()
copy): a subscription raised through the API, a checkout or an assistant billed its lines
at 0 against no income account, and took none of its plan's cadence unless create() copied
it. Each is an editable stored compute now.
"""

from datetime import date

from fullfinity.engine.base import as_company, get_model

from fullfinity.enterprise.subscriptions.tests.test_subscriptions import SubscriptionTestBase


class LinesDeriveOnEveryPathTest(SubscriptionTestBase):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Tax = get_model("Tax")
        cls.vat = await Tax.create(name="Sub Derive VAT", rate=10.0)
        await cls.product.update(sale_taxes=[["link", [cls.vat.id]]])
        # The category's account is a per-company setting: give it for the subscriptions'
        # company, which is not the one the test runs as.
        with as_company(cls.company.id):
            await cls.category.update(income_account=cls.income.id)

    async def _sub(self, **extra):
        Subscription = get_model("Subscription")
        vals = dict(
            contact=self.customer.id, company=self.company.id, currency=self.usd.id,
            recurring_plan=self.monthly.id, journal=self.sale_journal.id,
            start_date=date.today(),
        )
        vals.update(extra)
        return (await Subscription.create(**vals))[0]

    async def test_a_subscription_line_from_the_api_is_priced_and_taxed(self):
        Line = get_model("SubscriptionLine")
        sub = await self._sub()
        line = (await Line.create(subscription=sub.id, product=self.variant.id))[0]
        line = await Line.filter(id=line.id).prefetch_related("taxes").first()

        self.assertEqual(line.description, self.variant.display_name)
        self.assertEqual(line.unit_price, 100.0, "0 here is the line an API caller used to get")
        self.assertEqual(line.account_id, self.income.id)
        self.assertEqual([t.id for t in line.taxes], [self.vat.id])

        # Given values stand; a write that is not the product leaves them.
        given = (await Line.create(
            subscription=sub.id, product=self.variant.id, unit_price=60.0,
            description="Negotiated seat", taxes=[["set", []]],
        ))[0]
        await given.update(quantity=3)
        given = await Line.filter(id=given.id).prefetch_related("taxes").first()
        self.assertEqual(given.unit_price, 60.0)
        self.assertEqual(given.description, "Negotiated seat")
        self.assertEqual(list(given.taxes or []), [])

    async def test_the_form_derives_the_same_subscription_line(self):
        Line = get_model("SubscriptionLine")
        sub = await self._sub()
        on_form = await Line.new({"subscription": sub.id, "product": self.variant.id}, False)
        on_form, changed = await on_form.trigger_ui_effects("product")
        self.assertEqual(on_form.unit_price, 100.0)
        self.assertEqual(on_form.account.id, self.income.id)
        for field in ("unit_price", "description", "taxes"):
            self.assertIn(field, changed)

    async def test_a_plan_line_from_the_api_is_priced_and_taxed(self):
        PlanLine = get_model("PlanLine")
        plan = (await get_model("RecurringPlan").create(
            name="Derive Plan", code="derive", currency=self.usd.id, interval_count=1,
            interval_unit="Month", billing_timing="In Advance",
        ))[0]
        line = (await PlanLine.create(plan=plan.id, product=self.variant.id))[0]
        line = await PlanLine.filter(id=line.id).prefetch_related("taxes").first()
        self.assertEqual(line.description, self.variant.display_name)
        self.assertEqual(line.unit_price, 100.0)
        self.assertEqual([t.id for t in line.taxes], [self.vat.id])

        await line.update(product=None)
        line = await PlanLine.filter(id=line.id).first()
        self.assertEqual(line.description, self.variant.display_name, "free text stays")

    async def test_a_subscription_takes_its_plans_cadence_and_settings(self):
        annual = self.annual
        await annual.update(auto_post=True, auto_charge=False)
        sub = await self._sub(recurring_plan=annual.id)
        self.assertEqual((sub.interval_count, sub.interval_unit), (1, "Year"))
        self.assertTrue(sub.auto_post)
        self.assertFalse(sub.auto_charge)

        own = await self._sub(recurring_plan=annual.id, auto_charge=True, interval_count=2)
        self.assertTrue(own.auto_charge, "a setting given on the subscription stands")
        self.assertEqual(own.interval_count, 2)

        # Choosing another plan brings its cadence.
        await sub.update(recurring_plan=self.monthly.id)
        sub = await get_model("Subscription").filter(id=sub.id).first()
        self.assertEqual(sub.interval_unit, "Month")
