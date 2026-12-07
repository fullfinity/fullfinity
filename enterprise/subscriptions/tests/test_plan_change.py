# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Plans own their lines: a subscription instantiates (snapshots) its plan's
lines, and changing plan re-snapshots + prorates."""

from datetime import date

from fullfinity.engine.base import get_model

from fullfinity.enterprise.subscriptions.tests.test_subscriptions import SubscriptionTestBase


class TestPlanLines(SubscriptionTestBase):
    async def _plan_with_line(self, name, price, qty=1):
        RecurringPlan = get_model("RecurringPlan")
        PlanLine = get_model("PlanLine")
        plan = await RecurringPlan.create(
            name=name, code=name.lower(), currency=self.usd.id,
            interval_count=1, interval_unit="Month", billing_timing="In Advance",
            auto_post=False, auto_charge=False,
        )
        await PlanLine.create(
            plan=plan.id, product=self.variant.id, description="Seat",
            charge_type="Recurring", quantity=qty, unit_price=price, account=self.income.id,
            per_unit=True,   # the seats: what a quantity sets
        )
        return await RecurringPlan.filter(id=plan.id).first()

    async def test_create_snapshots_plan_lines(self):
        Subscription = get_model("Subscription")
        plan = await self._plan_with_line("PlanA", 40.0)
        # No lines supplied → the plan's lines are snapshotted in.
        sub = await Subscription.create(
            contact=self.customer.id, company=self.company.id, currency=self.usd.id,
            recurring_plan=plan.id, journal=self.sale_journal.id,
        )
        sub = await Subscription.filter(id=sub.id).prefetch_related("lines").first()
        self.assertEqual(len(sub.lines or []), 1)
        self.assertEqual(sub.lines[0].unit_price, 40.0)
        self.assertEqual(sub.lines[0].product_id, self.variant.id)
        # The plan's own per-period price computes too.
        plan = await get_model("RecurringPlan").filter(id=plan.id).first()
        self.assertEqual(plan.recurring_total, 40.0)

    async def test_supplied_lines_win_over_plan(self):
        Subscription = get_model("Subscription")
        plan = await self._plan_with_line("PlanB", 40.0)
        sub = await Subscription.create(
            contact=self.customer.id, company=self.company.id, currency=self.usd.id,
            recurring_plan=plan.id, journal=self.sale_journal.id,
            lines=[["create", {"product": self.variant.id, "description": "Custom",
                          "charge_type": "Recurring", "quantity": 5, "unit_price": 10.0,
                          "account": self.income.id}]],
        )
        sub = await Subscription.filter(id=sub.id).prefetch_related("lines").first()
        self.assertEqual(len(sub.lines), 1)
        self.assertEqual(sub.lines[0].unit_price, 10.0)  # not the plan's 40

    async def test_change_plan_swaps_lines_and_prorates_upgrade(self):
        Subscription = get_model("Subscription")
        FinancialDocument = get_model("FinancialDocument")
        MrrLog = get_model("SubscriptionMrrLog")
        basic = await self._plan_with_line("Basic", 30.0)
        pro = await self._plan_with_line("Pro", 90.0)

        sub = await Subscription.create(
            contact=self.customer.id, company=self.company.id, currency=self.usd.id,
            recurring_plan=basic.id, journal=self.sale_journal.id, auto_post=True,
            start_date=date.today(),
        )
        await (await Subscription.filter(id=sub.id).first()).action_confirm()
        base_invoices = await FinancialDocument.filter(subscription=sub.id).count()

        sub = await Subscription.filter(id=sub.id).first()
        await sub.action_change_plan(pro.id, quantity=2)  # Pro @ 90 × 2 seats

        sub = await Subscription.filter(id=sub.id).prefetch_related("lines", "recurring_plan").first()
        self.assertEqual(sub.recurring_plan.id, pro.id)
        line = sub.lines[0]
        self.assertEqual(line.unit_price, 90.0)
        self.assertEqual(line.quantity, 2)
        # Upgrade → a proration invoice was raised, and MRR expanded.
        self.assertEqual(await FinancialDocument.filter(subscription=sub.id).count(), base_invoices + 1)
        self.assertGreaterEqual(
            await MrrLog.filter(subscription=sub.id, event_type="Expansion").count(), 1
        )

    async def test_change_plan_preserves_independent_addon_lines(self):
        """A plan change replaces only the plan's OWN lines. An independently-added line (no
        source_plan — a per-server line on a consolidated subscription, or a staging add-on) SURVIVES,
        so switching tier never wipes — nor, via the line bridges, tears down — the account's other
        billable resources. This is the guard against the 'resize one server destroys them all' bug."""
        Subscription = get_model("Subscription")
        Line = get_model("SubscriptionLine")
        basic = await self._plan_with_line("BasicAO", 30.0)
        pro = await self._plan_with_line("ProAO", 90.0)

        sub = await Subscription.create(
            contact=self.customer.id, company=self.company.id, currency=self.usd.id,
            recurring_plan=basic.id, journal=self.sale_journal.id, auto_post=True,
            start_date=date.today(),
        )
        # The snapshotted primary line is stamped with its source plan...
        sub = await Subscription.filter(id=sub.id).prefetch_related("lines").first()
        self.assertEqual(sub.lines[0].source_plan_id, basic.id)
        await (await Subscription.filter(id=sub.id).first()).action_confirm()

        # ...and an independently-added line is NOT (it's an add-on / per-server resource).
        addon = (await Line.create(
            subscription=sub.id, description="Server 2", charge_type="Recurring",
            quantity=1, unit_price=25.0, account=self.income.id))[0]
        self.assertIsNone(addon.source_plan_id)

        await (await Subscription.filter(id=sub.id).first()).action_change_plan(pro.id)

        sub = await Subscription.filter(id=sub.id).prefetch_related("lines").first()
        self.assertEqual(len(sub.lines), 2)
        self.assertIn("Server 2", {l.description for l in sub.lines})
        # Old plan line (@30) replaced by the new plan's line (@90); the @25 add-on preserved.
        self.assertEqual(sorted(l.unit_price for l in sub.lines), [25.0, 90.0])

    async def test_portal_change_plan_url_and_default_on(self):
        Subscription = get_model("Subscription")
        plan = await self._plan_with_line("PlanD", 40.0)
        sub = await Subscription.create(
            contact=self.customer.id, company=self.company.id, currency=self.usd.id,
            recurring_plan=plan.id, journal=self.sale_journal.id,
        )
        sub = await Subscription.filter(id=sub.id).first()
        # Portal self-service is default-on (config unset) — no AccessError.
        result = await sub.action_portal_change_plan()
        self.assertEqual(result["type"], "url")
        self.assertIn(f"/portal/subscriptions/{sub.id}/change-plan", result["url"])

    async def test_change_plan_opener_returns_wizard(self):
        Subscription = get_model("Subscription")
        plan = await self._plan_with_line("PlanC", 40.0)
        sub = await Subscription.create(
            contact=self.customer.id, company=self.company.id, currency=self.usd.id,
            recurring_plan=plan.id, journal=self.sale_journal.id,
        )
        sub = await Subscription.filter(id=sub.id).first()
        action = await sub.action_open_change_plan_wizard()
        self.assertEqual(action["type"], "wizard")
        self.assertEqual(action["model"], "SubscriptionChangePlanWizard")


class TestChangeQuantity(SubscriptionTestBase):
    """The vertical-neutral standalone quantity-change action (with proration)."""

    async def _plan_with_line(self, name, price, qty=1):
        RecurringPlan = get_model("RecurringPlan")
        PlanLine = get_model("PlanLine")
        plan = await RecurringPlan.create(
            name=name, code=name.lower(), currency=self.usd.id,
            interval_count=1, interval_unit="Month", billing_timing="In Advance",
            auto_post=False, auto_charge=False,
        )
        await PlanLine.create(
            plan=plan.id, product=self.variant.id, description="Seat",
            charge_type="Recurring", quantity=qty, unit_price=price, account=self.income.id,
            per_unit=True,   # the seats: what a quantity sets
        )
        return await RecurringPlan.filter(id=plan.id).first()

    async def _active_sub(self, price=30.0, qty=2):
        Subscription = get_model("Subscription")
        plan = await self._plan_with_line("QtyPlan", price, qty=qty)
        sub = await Subscription.create(
            contact=self.customer.id, company=self.company.id, currency=self.usd.id,
            recurring_plan=plan.id, journal=self.sale_journal.id, auto_post=True,
            start_date=date.today(),
        )
        await (await Subscription.filter(id=sub.id).first()).action_confirm()
        return await Subscription.filter(id=sub.id).first()

    async def test_upgrade_prorates_and_sets_quantity(self):
        Subscription = get_model("Subscription")
        FinancialDocument = get_model("FinancialDocument")
        MrrLog = get_model("SubscriptionMrrLog")
        sub = await self._active_sub(qty=2)
        base = await FinancialDocument.filter(subscription=sub.id).count()

        await sub.action_change_quantity(5)

        sub = await Subscription.filter(id=sub.id).prefetch_related("lines").first()
        self.assertEqual(sub.lines[0].quantity, 5)
        self.assertEqual(
            await FinancialDocument.filter(subscription=sub.id).count(), base + 1,
            "an upgrade raises a proration invoice",
        )
        self.assertGreaterEqual(
            await MrrLog.filter(subscription=sub.id, event_type="Expansion").count(), 1
        )

    async def test_no_op_when_quantity_unchanged(self):
        Subscription = get_model("Subscription")
        FinancialDocument = get_model("FinancialDocument")
        sub = await self._active_sub(qty=3)
        base = await FinancialDocument.filter(subscription=sub.id).count()
        await sub.action_change_quantity(3)  # same → no proration
        self.assertEqual(await FinancialDocument.filter(subscription=sub.id).count(), base)

    async def test_invalid_quantity_rejected(self):
        from fullfinity.engine.exceptions import UserError
        sub = await self._active_sub()
        with self.assertRaises(UserError):
            await sub.action_change_quantity(0)
        with self.assertRaises(UserError):
            await sub.action_change_quantity(-4)

    async def test_ended_subscription_rejected(self):
        from fullfinity.engine.exceptions import UserError
        Subscription = get_model("Subscription")
        sub = await self._active_sub()
        await sub.action_churn()
        sub = await Subscription.filter(id=sub.id).first()
        with self.assertRaises(UserError):
            await sub.action_change_quantity(9)

    async def test_paused_rebaselines_without_invoice(self):
        Subscription = get_model("Subscription")
        FinancialDocument = get_model("FinancialDocument")
        sub = await self._active_sub(qty=2)
        # Paused (as the renewal at period end leaves it).
        await sub.with_ctx(pause_now=True).action_pause()
        sub = await Subscription.filter(id=sub.id).first()
        base = await FinancialDocument.filter(subscription=sub.id).count()
        await sub.action_change_quantity(6)
        sub = await Subscription.filter(id=sub.id).prefetch_related("lines").first()
        self.assertEqual(sub.lines[0].quantity, 6)
        self.assertEqual(
            await FinancialDocument.filter(subscription=sub.id).count(), base,
            "a paused subscription doesn't prorate — the new quantity governs the next invoice",
        )

    async def test_targets_a_specific_recurring_line(self):
        Subscription = get_model("Subscription")
        sub = await self._active_sub(qty=2)
        # Add a second recurring line, then resize only it by id.
        await sub.update(lines=[["create", {
            "product": self.variant.id, "description": "Add-on",
            "charge_type": "Recurring", "quantity": 1, "unit_price": 5.0,
            "account": self.income.id, "sequence": 20,
        }]])
        sub = await Subscription.filter(id=sub.id).prefetch_related("lines").first()
        addon = next(l for l in sub.lines if (l.description or "") == "Add-on")
        primary = next(l for l in sub.lines if l.id != addon.id)
        await sub.action_change_quantity(4, line=addon.id)
        sub = await Subscription.filter(id=sub.id).prefetch_related("lines").first()
        by_id = {l.id: l for l in sub.lines}
        self.assertEqual(by_id[addon.id].quantity, 4)
        self.assertEqual(by_id[primary.id].quantity, primary.quantity, "the primary line is untouched")


class TestSelfServiceQuantityIsWhole(SubscriptionTestBase):
    """A customer's own quantity is a whole number of at least 1, and no caller can set a
    non-finite one. The portal enforced it only in the browser: a posted `quantity=0.01`
    billed 1% of a seat from then on, after crediting the rest of the period."""

    async def test_the_portal_accepts_only_whole_quantities_of_at_least_one(self):
        from fullfinity.engine.base import UserError
        from fullfinity.enterprise.subscriptions.routes.subscription_portal import (
            SubscriptionPortalController,
        )

        parse = SubscriptionPortalController._subscription_portal_quantity
        self.assertEqual(parse("3"), 3)
        self.assertEqual(parse(None), 1)
        for bad in ("0.01", "0", "-2", "1.5", "inf", "nan", "abc"):
            try:
                parse(bad)
            except UserError:
                continue
            self.fail(f"{bad!r} was accepted as a quantity")

    async def test_the_model_refuses_a_non_finite_quantity(self):
        from fullfinity.engine.base import UserError

        Subscription = get_model("Subscription")
        plan = await TestPlanLines._plan_with_line(self, "Finite", 30.0)
        sub = await Subscription.create(
            contact=self.customer.id, company=self.company.id, currency=self.usd.id,
            recurring_plan=plan.id, journal=self.sale_journal.id, start_date=date.today(),
        )
        sub = await Subscription.filter(id=sub.id).first()
        for bad in (float("inf"), float("nan"), 0.0):
            with self.assertRaises(UserError):
                await sub.action_change_quantity(bad)
