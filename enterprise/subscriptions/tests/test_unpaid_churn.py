# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A subscription churned for non-payment can be paid back, and otherwise closes on its own clock.

It used to be treated as a cancellation: paying left it Cancelled (whatever it provided stayed off),
it closed at the end of the period the failed renewal had opened — a month on, or a year for an
annual plan — and nobody was told first. And a customer who saved a new card waited for the next
scheduled retry, days later, to be charged.

Run: ./fullfinity-server -c config.yaml test --module subscriptions -k unpaid_churn
"""
import uuid
from datetime import timedelta
from unittest import mock

from fullfinity.engine.base import get_model

from fullfinity.enterprise.subscriptions.tests.test_subscriptions import SubscriptionTestBase


class TestUnpaidChurn(SubscriptionTestBase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.customer = (await get_model("Contact").create(
            name="Lapsed Customer", entity_type="Person", is_customer=True,
            email=f"lapsed-{uuid.uuid4().hex[:6]}@example.com", company=cls.company.id,
        ))[0]
        # An online-payment integration whose charge raises: every charge declines.
        integration = await get_model("Integration").create(
            name="Declining Gateway", integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"), enabled=True)
        cls.token = await get_model("PaymentToken").create(
            token_reference=f"tok_{uuid.uuid4().hex[:8]}", integration=integration.id,
            contact=cls.customer.id, company=cls.company.id,
            payment_method_type="card", state="Active", verification_status="Verified",
        )

    async def _failed_sub(self):
        sub = await self._make_sub(auto_post=True, auto_charge=True, token=self.token)
        await sub.action_confirm()  # bills, the charge declines → Past Due
        sub = await get_model("Subscription").filter(id=sub.id).first()
        invoice = await get_model("FinancialDocument").filter(
            subscription__id=sub.id, state="Posted").first()
        return sub, invoice

    async def _churned_unpaid(self, days_ago=0):
        Subscription = get_model("Subscription")
        sub, invoice = await self._failed_sub()
        for _ in range(2):
            await sub.update(last_dunning_date=None)
            await Subscription.cron_dunning_retry()
            await self.run_jobs()
            sub = await Subscription.filter(id=sub.id).first()
        self.assertEqual((sub.state, sub.billing_status), ("Cancelled", "Suspended"))
        if days_ago:
            await sub.update(churn_date=sub.churn_date - timedelta(days=days_ago))
        return await Subscription.filter(id=sub.id).first(), invoice

    async def _state(self, sub):
        return (await get_model("Subscription").filter(id=sub.id).first()).state

    async def test_unpaid_closes_after_the_set_days_not_at_period_end(self):
        sub, _invoice = await self._churned_unpaid(days_ago=31)
        # The unpaid renewal's period runs on for weeks: it is not what decides any more.
        self.assertGreater(sub.current_period_end, sub.churn_date + timedelta(days=31))
        await get_model("Subscription").cron_close_churned()
        await self.run_jobs()
        self.assertEqual(await self._state(sub), "Closed")

    async def test_unpaid_waits_out_its_days_even_once_the_period_has_ended(self):
        sub, _invoice = await self._churned_unpaid(days_ago=5)
        await sub.update(current_period_end=sub.churn_date)
        await get_model("Subscription").cron_close_churned()
        await self.run_jobs()
        self.assertEqual(await self._state(sub), "Cancelled")

    async def test_a_cancellation_still_keeps_the_period_it_paid_for(self):
        sub = await self._make_sub()
        await sub.action_confirm()
        await sub.action_churn()
        sub = await get_model("Subscription").filter(id=sub.id).first()
        await sub.update(churn_date=sub.churn_date - timedelta(days=90))
        await get_model("Subscription").cron_close_churned()
        await self.run_jobs()
        self.assertEqual(await self._state(sub), "Cancelled")

    async def test_the_customer_is_warned_once_a_week_before(self):
        sub, _invoice = await self._churned_unpaid(days_ago=24)
        Subscription = get_model("Subscription")
        await Subscription.cron_close_churned()
        await self.run_jobs()
        await Subscription.cron_close_churned()
        await self.run_jobs()
        notices = await get_model("Message").filter(
            model="Subscription", document=sub.id, delivery_channel="Email").all()
        self.assertEqual(len(notices), 1)
        await sub.fetch_related("recurring_plan")
        # Named by the plan the customer bought, never by the internal code.
        self.assertIn(f"Your {sub.recurring_plan.name} subscription will be closed on", notices[0].name)
        self.assertNotIn(sub.code, notices[0].name + notices[0].content)
        self.assertEqual(await self._state(sub), "Cancelled")

    async def test_paying_everything_owed_brings_it_back(self):
        sub, invoice = await self._churned_unpaid(days_ago=10)
        await invoice.update(payment_status="Paid")
        sub = await get_model("Subscription").filter(id=sub.id).prefetch_related("close_reason").first()
        self.assertEqual((sub.state, sub.billing_status, sub.churn_date, sub.close_reason),
                         ("Active", "Current", None, None))
        self.assertEqual(sub.next_invoice_date, sub.current_period_end)
        reactivations = await get_model("SubscriptionMrrLog").filter(
            subscription=sub.id, event_type="Reactivation").count()
        self.assertEqual(reactivations, 1)

    async def test_a_new_card_is_charged_at_once(self):
        sub, _invoice = await self._churned_unpaid()
        with mock.patch.object(type(sub), "_charge_overdue", mock.AsyncMock(return_value="Charged")):
            self.assertTrue(await sub.charge_overdue_now())
        self.assertEqual(await self._state(sub), "Active")

    async def test_a_declined_new_card_is_not_counted_and_the_customer_is_told(self):
        sub, invoice = await self._churned_unpaid()
        before = await get_model("Message").filter(
            model="FinancialDocument", document=invoice.id, delivery_channel="Email").count()
        self.assertFalse(await sub.charge_overdue_now())
        sub = await get_model("Subscription").filter(id=sub.id).first()
        self.assertEqual((sub.state, sub.dunning_attempts), ("Cancelled", 3))
        after = await get_model("Message").filter(
            model="FinancialDocument", document=invoice.id, delivery_channel="Email").count()
        self.assertEqual(after, before + 1)

    async def test_zero_retry_attempts_suspends_on_the_first_failure(self):
        """0 is a real setting (#252): an `or 3` used to turn it back into three retries."""
        Configuration = get_model("Configuration")
        real = Configuration.get_config

        async def zero_attempts(field_name, company_id=None):
            if field_name == "subscription_dunning_max_attempts":
                return 0
            return await real(field_name, company_id)

        with mock.patch.object(Configuration, "get_config", zero_attempts):
            sub, _invoice = await self._failed_sub()
        self.assertEqual(sub.billing_status, "Suspended")

    async def test_closing_for_non_payment_credits_the_days_not_served(self):
        """#250: the unpaid invoice used to stay open in full for ever. The part of its period
        after the churn is credited; the days served stay owed."""
        from fullfinity.engine.base import company_today

        sub, invoice = await self._churned_unpaid()
        today = await company_today(sub.company_id)
        await invoice.update(supply_date=today - timedelta(days=10), supply_end_date=today + timedelta(days=20))
        await sub.update(churn_date=today)
        await get_model("Subscription").filter(id=sub.id).first()
        await (await get_model("Subscription").filter(id=sub.id).first()).action_close()

        FinancialDocument = get_model("FinancialDocument")
        note = await FinancialDocument.filter(
            type="Credit Note", source_document=invoice.number, state="Posted").first()
        self.assertIsNotNone(note, "the unserved part is credited")
        self.assertAlmostEqual(float(note.total_amount), float(invoice.total_amount) * 20 / 30, places=1)
        self.assertEqual((note.supply_date, note.supply_end_date), (today, today + timedelta(days=20)))
        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertAlmostEqual(float(invoice.total_due), float(invoice.total_amount) * 10 / 30, places=1)
