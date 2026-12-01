# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A trial with a card is told, before it ends, when the card will be charged.

A card trial converts by charging the card automatically. Without a reminder the first the
customer heard was the charge itself — and in the UK, among others, a subscription must warn
before a free trial turns into a paid one. Once, a few days before, with the amount and the card.

Run: ./fullfinity-server -c config.yaml test --module subscriptions -k test_trial_charge_reminder
"""
import uuid
from datetime import date, timedelta

from fullfinity.engine.base import get_model

from fullfinity.enterprise.subscriptions.tests.test_subscriptions import SubscriptionTestBase


class TestTrialChargeReminder(SubscriptionTestBase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.customer = (await get_model("Contact").create(
            name="Trial Customer", entity_type="Person", is_customer=True,
            email=f"trial-{uuid.uuid4().hex[:6]}@example.com", company=cls.company.id,
        ))[0]
        cls.integration = await get_model("Integration").create(
            name="Trial Gateway", integration_category="Online Payment", provides=await get_model("Integration").provides_commands("payments"), enabled=True)
        cls.token = (await get_model("PaymentToken").create(
            token_reference=f"tok_{uuid.uuid4().hex[:8]}", integration=cls.integration.id,
            contact=cls.customer.id, company=cls.company.id, payment_method_type="card",
            state="Active", verification_status="Verified",
            payment_method_details={"brand": "visa", "last4": "4242", "exp_month": 12, "exp_year": 2030},
        ))[0]
        cls.plan = (await get_model("RecurringPlan").create(
            name="Trial Monthly", interval_count=1, interval_unit="Month",
            billing_timing="In Advance", trial_days=14, auto_post=True, auto_charge=True,
        ))[0]

    async def _trial(self, ends_in, card=True):
        sub = await self._make_sub(plan=self.plan, auto_post=True, auto_charge=True,
                                   token=self.token if card else None)
        await sub.update(contact=self.customer.id)
        await sub.action_confirm()
        sub = await get_model("Subscription").filter(id=sub.id).first()
        self.assertEqual(sub.state, "Trial")
        await sub.update(trial_end_date=date.today() + timedelta(days=ends_in))
        return sub

    async def _emails(self, sub):
        return await get_model("Message").filter(
            model="Subscription", document=sub.id, delivery_channel="Email").all()

    async def test_told_once_three_days_before_with_amount_and_card(self):
        sub = await self._trial(ends_in=3)
        Subscription = get_model("Subscription")
        await Subscription.cron_remind_trials_before_charge()
        await Subscription.cron_remind_trials_before_charge()   # the next day's run
        emails = await self._emails(sub)
        self.assertEqual(len(emails), 1, "told exactly once")
        self.assertIn("4242", emails[0].content, "names the card that will be charged")
        self.assertIn("100", emails[0].content, "states the amount")

    async def test_not_yet_when_the_trial_ends_later(self):
        sub = await self._trial(ends_in=10)
        await get_model("Subscription").cron_remind_trials_before_charge()
        self.assertEqual(await self._emails(sub), [])

    async def test_a_cardless_trial_gets_its_own_reminder_not_this_one(self):
        sub = await self._trial(ends_in=3, card=False)
        await get_model("Subscription").cron_remind_trials_before_charge()
        self.assertEqual(await self._emails(sub), [])
