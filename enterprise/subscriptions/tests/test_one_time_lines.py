# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A One-Time line (a setup fee) is billed once, beside the recurring charge.

Every other test builds Recurring lines only, so the second charge type ran unexercised —
which is how a grid that could not set it went unnoticed. A subscription here carries one
Recurring line (100) and one One-Time setup fee (50):

- MRR counts only the recurring line;
- the next invoice amount includes the fee until it has been billed;
- the first invoice carries both lines, the next one only the recurring line;
- a plan's One-Time line is snapshotted onto the subscription as One-Time;
- a plan change prorates the recurring amount only;
- an ended subscription never bills a fee it had not billed yet.
"""


import yaml

from fullfinity.engine.base import get_model

from fullfinity.enterprise.subscriptions.tests.test_subscriptions import SubscriptionTestBase


class TestOneTimeLines(SubscriptionTestBase):

    async def _sub_with_setup_fee(self, plan=None):
        sub = await self._make_sub(plan=plan, price=100.0)
        await sub.update(lines=[["create", {
            "product": self.variant.id, "description": "Setup fee",
            "charge_type": "One-Time", "quantity": 1, "unit_price": 50.0,
        }]])
        return await get_model("Subscription").filter(id=sub.id).first()

    async def _invoice_line_prices(self, sub):
        invoices = await get_model("FinancialDocument").filter(subscription=sub.id).order_by("id ASC").all()
        out = []
        for invoice in invoices:
            await invoice.fetch_related("lines")
            out.append(sorted(line.unit_price for line in invoice.lines or []))
        return out

    async def test_mrr_counts_the_recurring_line_only(self):
        sub = await self._sub_with_setup_fee()
        await sub.action_confirm()
        sub = await get_model("Subscription").filter(id=sub.id).prefetch_related("lines").first()
        self.assertTrue(abs(sub.mrr - 100.0) < 0.5, f"MRR {sub.mrr}")
        fee = next(line for line in sub.lines if line.charge_type == "One-Time")
        self.assertEqual(fee.mrr, 0.0)
        self.assertEqual(sub.recurring_total, 100.0)

    async def test_the_fee_is_in_the_next_invoice_until_it_is_billed(self):
        sub = await self._sub_with_setup_fee()
        self.assertEqual(sub.next_invoice_amount, 150.0)
        await sub.action_confirm()   # In Advance: the first invoice goes out now
        sub = await get_model("Subscription").filter(id=sub.id).prefetch_related("lines").first()
        self.assertEqual(sub.next_invoice_amount, 100.0)
        fee = next(line for line in sub.lines if line.charge_type == "One-Time")
        self.assertTrue(fee.is_billed)

    async def test_the_first_invoice_carries_the_fee_and_the_next_does_not(self):
        sub = await self._sub_with_setup_fee()
        await sub.action_confirm()
        sub = await get_model("Subscription").filter(id=sub.id).first()
        await sub.action_generate_now()
        self.assertEqual(await self._invoice_line_prices(sub), [[50.0, 100.0], [100.0]])

    async def test_a_plans_one_time_line_is_snapshotted_as_one_time(self):
        plan = await get_model("RecurringPlan").create(
            name="With Setup", code="ws", currency=self.usd.id, interval_count=1,
            interval_unit="Month", billing_timing="In Advance", auto_post=False, auto_charge=False,
        )
        PlanLine = get_model("PlanLine")
        await PlanLine.create(
            plan=plan.id, product=self.variant.id, description="Seat",
            charge_type="Recurring", quantity=1, unit_price=30.0, account=self.income.id,
        )
        await PlanLine.create(
            plan=plan.id, product=self.variant.id, description="Setup",
            charge_type="One-Time", quantity=1, unit_price=50.0, account=self.income.id,
        )
        plan = await get_model("RecurringPlan").filter(id=plan.id).first()
        self.assertEqual(plan.recurring_total, 30.0)
        sub = await get_model("Subscription").create(
            contact=self.customer.id, company=self.company.id, currency=self.usd.id,
            recurring_plan=plan.id, journal=self.sale_journal.id,
        )
        sub = await get_model("Subscription").filter(id=sub.id).prefetch_related("lines").first()
        self.assertEqual(
            sorted((line.description, line.charge_type) for line in sub.lines),
            [("Seat", "Recurring"), ("Setup", "One-Time")],
        )

    async def test_a_plan_change_prorates_the_recurring_amount_only(self):
        sub = await self._sub_with_setup_fee()
        await sub.action_confirm()
        target = await get_model("RecurringPlan").create(
            name="Bigger", code="big", currency=self.usd.id, interval_count=1,
            interval_unit="Month", billing_timing="In Advance", auto_post=False, auto_charge=False,
        )
        await get_model("PlanLine").create(
            plan=target.id, product=self.variant.id, description="Seat",
            charge_type="Recurring", quantity=1, unit_price=160.0, account=self.income.id,
        )
        await get_model("PlanLine").create(
            plan=target.id, product=self.variant.id, description="Setup",
            charge_type="One-Time", quantity=1, unit_price=75.0, account=self.income.id,
        )
        sub = await get_model("Subscription").filter(id=sub.id).first()
        preview = await sub.preview_change(target.id)
        # The line added by hand stays beside the new plan's: 100 + 160 each period.
        self.assertEqual(preview["new_recurring_amount"], 260.0)
        # Billed now: the new seat line for the rest of the period, never either setup fee.
        self.assertLessEqual(preview["amount_now"], 160.0)

    async def test_an_ended_subscription_never_bills_an_unbilled_fee(self):
        sub = await self._sub_with_setup_fee(plan=self.annual)   # a trial: nothing billed yet
        await sub.action_confirm()
        sub = await get_model("Subscription").filter(id=sub.id).first()
        self.assertEqual(sub.state, "Trial")
        await sub.action_churn()
        sub = await get_model("Subscription").filter(id=sub.id).first()
        self.assertEqual(sub.next_invoice_amount, 0.0)
        await get_model("Subscription").cron_generate_invoices()
        await self.run_jobs()
        self.assertEqual(await self._invoice_line_prices(sub), [])


class TestChargeTypeIsEditableInTheLineGrids(SubscriptionTestBase):
    """Both line grids edit rows inline, so the charge type must be an input there. It was a
    Badge — a display widget — and every line stayed on the default "Recurring"."""

    async def test_charge_type_is_not_a_display_widget(self):
        import pathlib
        views = pathlib.Path(__file__).resolve().parents[1] / "views"
        for name, identifier in (
            ("subscription_views.yaml", "subscription_line_list_view"),
            ("recurring_plan_views.yaml", "plan_line_list_view"),
        ):
            records = yaml.safe_load((views / name).read_text())
            view = next(r for r in records if r.get("identifier") == identifier)
            arch = view["arch"][0]
            self.assertTrue(arch.get("editable"), identifier)
            node = next(n for n in arch["content"] if n.get("name") == "charge_type")
            props = node.get("properties") or {}
            self.assertNotEqual(props.get("widget"), "Badge", identifier)
            self.assertFalse(props.get("readonly"), identifier)
