# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Subscription.preview_change — the Stripe-grade "what will this cost" preview shown before a
customer confirms a plan/quantity change. Mirrors the proration the commit performs, no side effects."""
from datetime import date

from fullfinity.engine.base import get_model

from fullfinity.enterprise.subscriptions.tests.test_subscriptions import SubscriptionTestBase


class TestProrationPreview(SubscriptionTestBase):
    async def _plan(self, name, price, qty=1):
        RecurringPlan = get_model("RecurringPlan")
        PlanLine = get_model("PlanLine")
        plan = await RecurringPlan.create(
            name=name, code=name.lower(), currency=self.usd.id, interval_count=1,
            interval_unit="Month", billing_timing="In Advance", auto_post=False, auto_charge=False)
        await PlanLine.create(
            plan=plan.id, product=self.variant.id, description="Seat", charge_type="Recurring",
            quantity=qty, unit_price=price, account=self.income.id, per_unit=True)
        return await RecurringPlan.filter(id=plan.id).first()

    async def _active_sub_on(self, plan):
        Subscription = get_model("Subscription")
        sub = await Subscription.create(
            contact=self.customer.id, company=self.company.id, currency=self.usd.id,
            recurring_plan=plan.id, journal=self.sale_journal.id, auto_post=True,
            start_date=date.today())
        await (await Subscription.filter(id=sub.id).first()).action_confirm()
        return await Subscription.filter(id=sub.id).first()

    async def test_upgrade_preview_is_a_prorated_charge(self):
        basic = await self._plan("Basic", 30.0)
        pro = await self._plan("Pro", 90.0)
        sub = await self._active_sub_on(basic)

        preview = await sub.preview_change(pro.id)

        self.assertEqual(preview["new_recurring_amount"], 90.0)
        self.assertFalse(preview["is_credit"])        # upgrade → charge
        self.assertTrue(preview["prorated"])
        self.assertGreater(preview["amount_now"], 0)  # something due now
        self.assertLessEqual(preview["amount_now"], 60.0)  # at most the full delta (90-30)

    async def test_downgrade_preview_is_a_credit(self):
        basic = await self._plan("Basic", 30.0)
        pro = await self._plan("Pro", 90.0)
        sub = await self._active_sub_on(pro)

        preview = await sub.preview_change(basic.id)

        self.assertEqual(preview["new_recurring_amount"], 30.0)
        self.assertTrue(preview["is_credit"])         # downgrade → credit

    async def test_quantity_scales_the_recurring_amount(self):
        plan = await self._plan("Seats", 10.0, qty=1)
        sub = await self._active_sub_on(plan)

        preview = await sub.preview_change(plan.id, quantity=5)

        self.assertEqual(preview["new_recurring_amount"], 50.0)  # 5 × 10

    async def test_preview_has_no_side_effects(self):
        basic = await self._plan("Basic", 30.0)
        pro = await self._plan("Pro", 90.0)
        sub = await self._active_sub_on(basic)
        await sub.preview_change(pro.id)
        # The subscription is untouched — still on Basic.
        sub = await get_model("Subscription").filter(id=sub.id).prefetch_related("recurring_plan").first()
        self.assertEqual(sub.recurring_plan.name, "Basic")
