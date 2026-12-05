# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Change Plan (#258): a subscription moves to another plan now or when its period ends.

* On the same billing period, now: the lines change and the difference for the rest of the
  period is billed line by line. A line selling a product both plans sell stays (and keeps its
  discount); lines priced per unit keep the customer's quantity; fixed fees take the plan's; a
  one-time fee already paid is not charged again.
* On another billing period, now: the current period ends today — the unused part credited —
  and a period on the new plan starts today, invoiced in full, the credit set against it.
* At the end of the period: nothing changes or is billed until the period's billing, which
  bills the first period of the new plan.
* The preview is what is billed, for each of these.

Also the `data` fixture for ledger entry 6 (`mark_the_line_sold_by_the_unit`).

Run with:
    ./fullfinity-server -c config.yaml test --module subscriptions -k test_change_plan
"""

import uuid
from datetime import timedelta

from dateutil.relativedelta import relativedelta

from fullfinity.engine.base import UserError, company_today, get_model
from fullfinity.enterprise.subscriptions.migrations import mark_the_line_sold_by_the_unit
from fullfinity.enterprise.subscriptions.tests.test_itemised_proration import ItemisedProrationBase


class ChangePlanBase(ItemisedProrationBase):
    """Plans of a fixed base fee, seats priced per unit, and a one-time setup fee, all taxed at
    10%. The subscription's period is 30 days with 20 left unless a test says otherwise."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        u = uuid.uuid4().hex[:6]
        Product = get_model("Product")
        Variant = get_model("ProductVariant")

        async def product(name, price):
            p = await Product.create(name=name, default_code=f"{name[:3].upper()}-{u}",
                                     category=cls.category.id, sale_price=price,
                                     sale_allowed=True, is_subscription=True)
            await p.update(sale_taxes=[["set", [cls.tax.id]]])
            return await Variant.filter(product=p.id).first()

        cls.base = await product("Base Fee", 50.0)
        cls.seat = await product("Seat", 10.0)
        cls.setup = await product("Setup", 100.0)
        cls.team = await cls._plan("Team", "Month", base=50.0, seat=10.0)
        cls.business = await cls._plan("Business", "Month", base=80.0, seat=15.0)
        cls.team_yearly = await cls._plan("Team Yearly", "Year", base=500.0, seat=100.0)

    @classmethod
    async def _plan(cls, name, unit, base, seat, timing="In Advance", trial_days=0, setup=True):
        RecurringPlan = get_model("RecurringPlan")
        plan = await RecurringPlan.create(
            name=name, code=f"p_{uuid.uuid4().hex[:6]}", currency=cls.usd.id, interval_count=1,
            interval_unit=unit, billing_timing=timing, auto_post=True, auto_charge=False,
            trial_days=trial_days)
        PlanLine = get_model("PlanLine")
        await PlanLine.create(plan=plan.id, sequence=10, product=cls.base.id, description="Base fee",
                              charge_type="Recurring", quantity=1, unit_price=base)
        await PlanLine.create(plan=plan.id, sequence=20, product=cls.seat.id, description="Seats",
                              charge_type="Recurring", quantity=1, unit_price=seat, per_unit=True)
        if setup:
            await PlanLine.create(plan=plan.id, sequence=30, product=cls.setup.id,
                                  description="Setup", charge_type="One-Time", quantity=1,
                                  unit_price=100.0)
        return await RecurringPlan.filter(id=plan.id).first()

    async def _subscribe(self, plan, seats=5, used=10, left=20):
        """A confirmed subscription to `plan` with `seats`, whose period started `used` days ago
        and ends in `left`."""
        Subscription = get_model("Subscription")
        sub = (await Subscription.create(
            contact=self.customer.id, company=self.company.id, currency=self.usd.id,
            recurring_plan=plan.id, journal=self.sale_journal.id))[0]
        sub = await self._reload(sub)
        await get_model("SubscriptionLine").update(sub.per_unit_lines(), quantity=seats)
        await (await Subscription.filter(id=sub.id).first()).action_confirm()
        sub = await self._reload(sub)
        if sub.state == "Active":
            today = await company_today(self.company.id)
            await sub.update(current_period_start=today - timedelta(days=used),
                             current_period_end=today + timedelta(days=left),
                             next_invoice_date=today + timedelta(days=left))
        return await self._reload(sub)

    async def _reload(self, sub):
        return await get_model("Subscription").filter(id=sub.id).prefetch_related(
            "lines", "recurring_plan").first()

    def _line(self, sub, variant):
        return next(line for line in sub.lines if line.product_id == variant.id)

    async def _docs(self, sub, doc_type, after_id=0):
        return await get_model("FinancialDocument").filter(
            subscription=sub.id, type=doc_type, id__gt=after_id,
        ).order_by("id ASC").prefetch_related("lines").all()

    async def _last_doc_id(self, sub):
        last = await get_model("FinancialDocument").filter(subscription=sub.id).order_by(
            "id DESC").first()
        return last.id if last else 0


class TestChangePlanNow(ChangePlanBase):
    async def test_a_tier_on_the_same_period_bills_the_difference_and_keeps_the_lines(self):
        sub = await self._subscribe(self.team, seats=5)
        base, seats = self._line(sub, self.base), self._line(sub, self.seat)
        await base.update(discount=10.0)      # negotiated with this customer
        await sub.apply_changes()             # ...and settled
        sub = await self._reload(sub)
        mark = await self._last_doc_id(sub)

        preview = await sub.preview_change(self.business.id)
        outcome = await sub.action_change_plan(self.business.id)

        sub = await self._reload(sub)
        self.assertEqual(sub.recurring_plan_id, self.business.id)
        self.assertFalse(outcome["scheduled"])
        # The same lines, now the new tier's: the seats keep the customer's 5, the fee its discount.
        self.assertEqual(self._line(sub, self.base).id, base.id)
        self.assertEqual(self._line(sub, self.seat).id, seats.id)
        self.assertEqual(self._line(sub, self.seat).quantity, 5)
        self.assertAlmostEqual(self._line(sub, self.base).discount, 10.0)
        self.assertAlmostEqual(self._line(sub, self.base).unit_price, 80.0)
        # The setup fee was paid on the first invoice: it is not charged again, nor added twice.
        setups = [line for line in sub.lines if line.product_id == self.setup.id]
        self.assertEqual(len(setups), 1)
        self.assertTrue(setups[0].is_billed)
        [inv] = await self._docs(sub, "Customer Invoice", mark)
        self.assertEqual(len(inv.lines), 2)
        # Fee (80 - 50) × 90% + seats 5 × (15 - 10), for 20 of 30 days, + 10% tax.
        self.assertAlmostEqual(sum(l.quantity * l.unit_price for l in inv.lines),
                               (27.0 + 25.0) * 2 / 3, places=2)
        self.assertAlmostEqual(preview["amount_now"], inv.total_amount)
        self.assertFalse(preview["is_credit"])
        self.assertAlmostEqual(preview["new_recurring_amount"], 72.0 + 75.0)

    async def test_a_quantity_with_the_change_sets_only_the_lines_priced_per_unit(self):
        sub = await self._subscribe(self.team, seats=5)
        await sub.action_change_plan(self.business.id, quantity=8)
        sub = await self._reload(sub)
        self.assertEqual(self._line(sub, self.seat).quantity, 8)
        self.assertEqual(self._line(sub, self.base).quantity, 1)

    async def test_a_plan_with_no_line_per_unit_takes_no_quantity(self):
        sub = await self._subscribe(self.team)
        flat = await self._plan("Flat", "Month", base=60.0, seat=0.0)
        await get_model("PlanLine").filter(plan=flat.id).update(per_unit=False)
        with self.assertRaises(UserError):
            await sub.action_change_plan(flat.id, quantity=3)

    async def test_a_plan_priced_in_another_currency_is_refused(self):
        sub = await self._subscribe(self.team)
        eur = await get_model("Currency").filter(name="EUR").first() or await get_model(
            "Currency").create(name="EUR", symbol="€", rounding=0.01)
        other = await self._plan("Euro", "Month", base=50.0, seat=10.0)
        await other.update(currency=eur.id)
        with self.assertRaises(UserError):
            await sub.action_change_plan(other.id)

    async def test_monthly_to_yearly_ends_the_month_and_starts_a_year_today(self):
        sub = await self._subscribe(self.team, seats=5)
        mark = await self._last_doc_id(sub)
        today = await company_today(self.company.id)

        preview = await sub.preview_change(self.team_yearly.id)
        outcome = await sub.action_change_plan(self.team_yearly.id)

        sub = await self._reload(sub)
        [note] = await self._docs(sub, "Credit Note", mark)
        [inv] = await self._docs(sub, "Customer Invoice", mark)
        # The unused 20 of 30 days of the month: fee 50 and 5 seats at 10, + tax.
        # (Each line is rounded on its own, so a cent either way.)
        self.assertLess(abs(note.total_amount - 100.0 * 2 / 3 * 1.1), 0.015)
        # A whole year on the new plan: fee 500 and 5 seats at 100, + tax. No setup fee again.
        self.assertAlmostEqual(inv.total_amount, 1100.0)
        self.assertEqual(len(inv.lines), 2)
        self.assertEqual((sub.current_period_start, sub.current_period_end),
                         (today, today + relativedelta(years=1)))
        self.assertEqual(sub.next_invoice_date, today + relativedelta(years=1))
        self.assertEqual(sub.interval_unit, "Year")
        # The credit is used on the new invoice; the preview said what is owed.
        inv = await get_model("FinancialDocument").filter(id=inv.id).first()
        self.assertAlmostEqual(inv.total_due, inv.total_amount - note.total_amount, places=2)
        self.assertFalse(preview["is_credit"])
        self.assertAlmostEqual(preview["amount_now"], inv.total_amount - note.total_amount, places=2)
        self.assertEqual(outcome["invoice"].id, inv.id)
        # The next change is prorated against the year now billed.
        rows = await get_model("SubscriptionBilledLine").filter(subscription=sub.id).all()
        self.assertAlmostEqual(sum(r.subtotal for r in rows), 1000.0)

    async def test_yearly_to_monthly_credits_the_unused_year_and_bills_a_month(self):
        sub = await self._subscribe(self.team_yearly, seats=5, used=183, left=182)
        mark = await self._last_doc_id(sub)
        today = await company_today(self.company.id)

        preview = await sub.preview_change(self.team.id)
        await sub.action_change_plan(self.team.id)

        sub = await self._reload(sub)
        [note] = await self._docs(sub, "Credit Note", mark)
        [inv] = await self._docs(sub, "Customer Invoice", mark)
        self.assertAlmostEqual(note.total_amount, round(1000.0 * 182 / 365 * 1.1, 2), places=1)
        self.assertAlmostEqual(inv.total_amount, 110.0)
        self.assertEqual(sub.current_period_end, today + relativedelta(months=1))
        # More credit than the month: nothing is owed, and the preview says what is left over.
        self.assertTrue(preview["is_credit"])
        self.assertAlmostEqual(preview["amount_now"], note.total_amount - inv.total_amount, places=2)

    async def test_on_a_trial_the_plan_changes_and_nothing_is_billed(self):
        trial = await self._plan("Team Trial", "Month", base=50.0, seat=10.0, trial_days=14)
        sub = await self._subscribe(trial, seats=3)
        self.assertEqual(sub.state, "Trial")
        await sub.action_change_plan(self.team_yearly.id)
        sub = await self._reload(sub)
        self.assertEqual(sub.recurring_plan_id, self.team_yearly.id)
        self.assertEqual(self._line(sub, self.seat).quantity, 3)
        self.assertEqual(len(await self._docs(sub, "Customer Invoice")), 0)


class TestChangePlanAtPeriodEnd(ChangePlanBase):
    async def _renew(self, sub):
        """The period ends today and the billing run bills the next one."""
        today = await company_today(self.company.id)
        await sub.update(current_period_end=today, next_invoice_date=today)
        sub = await get_model("Subscription").filter(id=sub.id).first()
        await sub.generate_invoice(as_of=today)
        return await self._reload(sub)

    async def test_nothing_changes_until_the_period_ends_then_the_new_plan_is_billed(self):
        sub = await self._subscribe(self.team, seats=5)
        mark = await self._last_doc_id(sub)

        preview = await sub.preview_change(self.business.id, timing="At Period End")
        outcome = await sub.action_change_plan(self.business.id, timing="At Period End")

        self.assertTrue(outcome["scheduled"])
        sub = await self._reload(sub)
        self.assertEqual(sub.recurring_plan_id, self.team.id)
        self.assertEqual(sub.scheduled_plan_id, self.business.id)
        self.assertEqual(sub.scheduled_plan_date, sub.current_period_end)
        self.assertEqual(await self._last_doc_id(sub), mark)
        self.assertEqual(preview["amount_now"], 0.0)
        self.assertEqual(preview["takes_effect"], sub.current_period_end.isoformat())
        self.assertAlmostEqual(preview["new_recurring_amount"], 80.0 + 75.0)

        sub = await self._renew(sub)
        self.assertEqual(sub.recurring_plan_id, self.business.id)
        self.assertIsNone(sub.scheduled_plan_id)
        [inv] = await self._docs(sub, "Customer Invoice", mark)
        self.assertAlmostEqual(inv.total_amount, (80.0 + 75.0) * 1.1)

    async def test_at_period_end_onto_a_year_the_next_period_is_a_year(self):
        sub = await self._subscribe(self.team, seats=5)
        await sub.action_change_plan(self.team_yearly.id, timing="At Period End")
        today = await company_today(self.company.id)
        sub = await self._renew(sub)
        self.assertEqual(sub.recurring_plan_id, self.team_yearly.id)
        self.assertEqual((sub.current_period_start, sub.current_period_end),
                         (today, today + relativedelta(years=1)))

    async def test_keeping_the_current_plan_drops_the_change(self):
        sub = await self._subscribe(self.team, seats=5)
        await sub.action_change_plan(self.business.id, timing="At Period End")
        await sub.action_cancel_scheduled_plan()
        sub = await self._renew(sub)
        self.assertEqual(sub.recurring_plan_id, self.team.id)

    async def test_a_change_now_replaces_one_scheduled(self):
        sub = await self._subscribe(self.team, seats=5)
        await sub.action_change_plan(self.business.id, timing="At Period End")
        await sub.action_change_plan(self.business.id)
        sub = await self._reload(sub)
        self.assertIsNone(sub.scheduled_plan_id)
        self.assertEqual(sub.recurring_plan_id, self.business.id)

    async def test_a_change_for_the_end_of_a_trial_is_made_when_it_ends(self):
        trial = await self._plan("Team Trial", "Month", base=50.0, seat=10.0, trial_days=14)
        sub = await self._subscribe(trial, seats=3)
        await sub.action_change_plan(self.business.id, timing="At Period End")
        sub = await self._reload(sub)
        self.assertEqual(sub.scheduled_plan_date, sub.trial_end_date)
        await sub._activate_trial()
        sub = await self._reload(sub)
        self.assertEqual(sub.recurring_plan_id, self.business.id)
        self.assertEqual(self._line(sub, self.seat).quantity, 3)

    async def test_in_arrears_the_ending_period_is_billed_on_the_old_plan(self):
        team = await self._plan("Team Arrears", "Month", base=50.0, seat=10.0, timing="In Arrears",
                                setup=False)
        business = await self._plan("Business Arrears", "Month", base=80.0, seat=15.0,
                                    timing="In Arrears", setup=False)
        sub = await self._subscribe(team, seats=5)
        mark = await self._last_doc_id(sub)
        await sub.action_change_plan(business.id, timing="At Period End")
        today = await company_today(self.company.id)
        await sub.update(current_period_end=today, next_invoice_date=today)
        sub = await get_model("Subscription").filter(id=sub.id).first()
        await sub.generate_invoice(as_of=today)
        sub = await self._reload(sub)
        [inv] = await self._docs(sub, "Customer Invoice", mark)
        self.assertAlmostEqual(inv.total_amount, (50.0 + 50.0) * 1.1)   # the old plan's period
        self.assertEqual(sub.recurring_plan_id, business.id)            # the next is the new plan's
        self.assertEqual(sub.current_period_start, today)
        rows = await get_model("SubscriptionBilledLine").filter(subscription=sub.id).all()
        self.assertAlmostEqual(sum(r.subtotal for r in rows), 80.0 + 75.0)


class TestChangeQuantityPerUnit(ChangePlanBase):
    async def test_a_quantity_change_leaves_the_fixed_fee_alone(self):
        sub = await self._subscribe(self.team, seats=5)
        mark = await self._last_doc_id(sub)
        await sub.action_change_quantity(8)
        sub = await self._reload(sub)
        self.assertEqual(self._line(sub, self.seat).quantity, 8)
        self.assertEqual(self._line(sub, self.base).quantity, 1)
        [inv] = await self._docs(sub, "Customer Invoice", mark)
        self.assertAlmostEqual(inv.total_amount, round(3 * 10.0 * 2 / 3 * 1.1, 2))

    async def test_a_subscription_sold_by_no_unit_refuses_a_quantity(self):
        sub = await self._subscribe(self.team)
        await get_model("SubscriptionLine").update(sub.per_unit_lines(), per_unit=False)
        sub = await self._reload(sub)
        with self.assertRaises(UserError):
            await sub.action_change_quantity(3)


class TestChangePlanWizard(ChangePlanBase):
    async def test_the_wizard_previews_and_schedules(self):
        sub = await self._subscribe(self.team, seats=5)
        action = await sub.action_open_change_plan_wizard()
        Wizard = get_model("SubscriptionChangePlanWizard")
        wizard = await Wizard.new({}, ctx=action["ctx"])
        self.assertEqual(wizard.quantity, 5)
        wizard.new_plan = self.team_yearly
        await wizard.on_change_preview()
        self.assertTrue(wizard.asks_quantity)
        self.assertGreater(wizard.amount_now, 0)
        self.assertAlmostEqual(wizard.new_recurring_amount, 1000.0)

        wizard.timing = "At Period End"
        await wizard.on_change_preview()
        self.assertEqual(wizard.amount_now, 0.0)
        self.assertEqual(wizard.takes_effect, sub.current_period_end)
        result = await wizard.action_confirm()
        self.assertEqual(result["type"], "notify")
        sub = await self._reload(sub)
        self.assertEqual(sub.scheduled_plan_id, self.team_yearly.id)


class TestMarkTheLineSoldByTheUnit(ChangePlanBase):
    async def test_the_first_recurring_line_is_marked_where_none_is(self):
        plan = await self._plan("Old", "Month", base=50.0, seat=10.0)
        await get_model("PlanLine").filter(plan=plan.id).update(per_unit=False)
        sub = await self._subscribe(plan, seats=2)
        await get_model("SubscriptionLine").filter(subscription=sub.id).update(per_unit=False)

        await mark_the_line_sold_by_the_unit(None)
        await mark_the_line_sold_by_the_unit(None)    # idempotent

        marked = await get_model("PlanLine").filter(plan=plan.id, per_unit=True).all()
        self.assertEqual([l.product_id for l in marked], [self.base.id])
        sub = await self._reload(sub)
        self.assertEqual([l.product_id for l in sub.per_unit_lines()], [self.base.id])
        # A plan that already says which line is per unit is left as it is.
        self.assertEqual([l.product_id for l in await get_model("PlanLine").filter(
            plan=self.team.id, per_unit=True).all()], [self.seat.id])


class TestALinePricedPerUnitCarriesTheSubscriptionsQuantity(ChangePlanBase):
    """Changing one line priced per unit changes every such line — the quantity is the
    subscription's — on one invoice, and the preview says so. A fixed fee from the plan is not
    the customer's to multiply; a line added on its own keeps its own quantity."""

    async def _two_per_unit(self):
        sub = await self._subscribe(self.team, seats=5)
        support = (await get_model("SubscriptionLine").create(
            subscription=sub.id, product=self.storage.id, description="Support per user",
            charge_type="Recurring", quantity=5, unit_price=2.0, per_unit=True))[0]
        await sub.apply_changes()        # settled: billed from here
        return await self._reload(sub), support

    async def test_changing_one_changes_them_all_on_one_invoice(self):
        sub, support = await self._two_per_unit()
        mark = await self._last_doc_id(sub)
        seats = self._line(sub, self.seat)

        preview = await sub.preview_line_change(seats, quantity=8)
        outcome = await sub.change_line(seats, quantity=8)

        sub = await self._reload(sub)
        self.assertEqual(self._line(sub, self.seat).quantity, 8)
        self.assertEqual(next(l for l in sub.lines if l.id == support.id).quantity, 8)
        self.assertEqual(self._line(sub, self.base).quantity, 1)
        [inv] = await self._docs(sub, "Customer Invoice", mark)
        self.assertEqual(outcome["invoice"].id, inv.id)
        self.assertEqual(len(inv.lines), 2)
        self.assertAlmostEqual(preview["amount_now"], inv.total_amount)
        self.assertAlmostEqual(preview["new_recurring_amount"], 50.0 + 8 * 10.0 + 8 * 2.0)

    async def test_what_the_customer_may_change_follows_the_lines(self):
        sub, _support = await self._two_per_unit()
        seats = await sub.line_change_choices(self._line(sub, self.seat))
        self.assertTrue(seats["quantity"])
        self.assertTrue(seats["note"])          # says the other line moves with it
        # The plan's base fee has no other version and no quantity of the customer's: no Change.
        self.assertIsNone(await sub.line_change_choices(self._line(sub, self.base)))
        added = (await get_model("SubscriptionLine").create(
            subscription=sub.id, product=self.storage.id, description="Extra storage",
            charge_type="Recurring", quantity=10, unit_price=1.5))[0]
        sub = await self._reload(sub)
        self.assertTrue((await sub.line_change_choices(added))["quantity"])
