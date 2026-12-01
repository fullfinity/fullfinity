# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A failed automatic payment reaches the customer, and paying gets them back in good standing.

Each of these failed silently before: dunning only wrote an internal note, so the customer was
never told; paying the invoice left the subscription Past Due until a retry run, and that run
counted the paid invoice as one more failure and could churn a customer who had just paid.

Run: ./fullfinity-server -c config.yaml test --module subscriptions -k payment_failed_recovery
"""
import uuid
from datetime import date, timedelta

from fullfinity.engine.base import as_company, get_model

from fullfinity.enterprise.subscriptions.tests.test_subscriptions import SubscriptionTestBase


class TestPaymentFailedRecovery(SubscriptionTestBase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Contact = get_model("Contact")
        cls.customer = (await Contact.create(
            name="Reachable Customer", entity_type="Person", is_customer=True,
            email=f"billing-{uuid.uuid4().hex[:6]}@example.com", company=cls.company.id,
        ))[0]
        # A plain online-payment integration whose base charge_saved_token raises: a deterministic
        # decline, as in TestDunning.
        cls.integration = await get_model("Integration").create(
            name="Failing Gateway", integration_category="Online Payment", provides=await get_model("Integration").provides_commands("payments"), enabled=True,
        )
        cls.token = await get_model("PaymentToken").create(
            token_reference=f"tok_{uuid.uuid4().hex[:8]}", integration=cls.integration.id,
            contact=cls.customer.id, company=cls.company.id,
            payment_method_type="card", state="Active", verification_status="Verified",
        )

    async def _failed_sub(self):
        sub = await self._make_sub(auto_post=True, auto_charge=True, token=self.token)
        await sub.action_confirm()  # bills, the charge fails → Past Due
        sub = await get_model("Subscription").filter(id=sub.id).first()
        self.assertEqual(sub.billing_status, "Past Due")
        invoice = await get_model("FinancialDocument").filter(
            subscription__id=sub.id, state="Posted").first()
        return sub, invoice

    async def test_the_customer_is_emailed_a_link_to_pay(self):
        sub, invoice = await self._failed_sub()
        emails = await get_model("Message").filter(
            model="FinancialDocument", document=invoice.id, delivery_channel="Email").all()
        self.assertEqual(len(emails), 1)
        self.assertIn(invoice.number, emails[0].name)  # a Message keeps its subject in `name`
        link = await get_model("PaymentLink").filter(
            financial_document=invoice.id, state="Active").first()
        self.assertIsNotNone(link)
        self.assertIn(link.code, emails[0].content)

    async def test_the_customer_is_emailed_when_a_subscriptions_manager_confirms(self):
        # A subscriptions manager holds no Online Payments rights. Confirm used to raise on the
        # payment transaction its own charge created, and once past that, reading the invoice's
        # payment link was refused, so the customer was never emailed.
        sub = await self._make_sub(auto_post=True, auto_charge=True, token=self.token)
        async with self.act_as_role("subscriptions_manager"):
            with as_company(self.company.id):
                await sub.action_confirm()
        invoice = await get_model("FinancialDocument").filter(
            subscription__id=sub.id, state="Posted").first()
        emails = await get_model("Message").filter(
            model="FinancialDocument", document=invoice.id, delivery_channel="Email").all()
        self.assertEqual(len(emails), 1, "the customer was not told their payment failed")

    async def test_a_second_failure_reuses_the_same_payment_link(self):
        sub, invoice = await self._failed_sub()
        await sub.update(last_dunning_date=None)
        await get_model("Subscription").cron_dunning_retry()
        links = await get_model("PaymentLink").filter(financial_document=invoice.id).count()
        self.assertEqual(links, 1)

    async def test_a_customer_with_no_email_is_noted_not_silent(self):
        Contact = get_model("Contact")
        silent = (await Contact.create(
            name="No Email Ltd", entity_type="Company", is_customer=True, company=self.company.id))[0]
        token = (await get_model("PaymentToken").create(
            token_reference=f"tok_{uuid.uuid4().hex[:8]}", integration=self.integration.id,
            contact=silent.id, company=self.company.id,
            payment_method_type="card", state="Active", verification_status="Verified",
        ))[0]
        sub = await self._make_sub(auto_post=True, auto_charge=True, token=token)
        await sub.update(contact=silent.id)
        await sub.action_confirm()
        notes = await get_model("Message").filter(model="Subscription", document=sub.id).all()
        self.assertTrue(any("no email address" in (n.content or "") for n in notes))

    async def test_paying_the_invoice_restores_good_standing(self):
        sub, invoice = await self._failed_sub()
        # payment_status is a stored calculated field; a reconciled payment writes it through
        # update(), which is the seam this reacts to.
        await invoice.update(payment_status="Paid")
        sub = await get_model("Subscription").filter(id=sub.id).first()
        self.assertEqual(sub.billing_status, "Current")
        self.assertEqual(sub.dunning_attempts, 0)

    async def test_a_retry_with_nothing_owed_does_not_count_a_failure(self):
        Subscription = get_model("Subscription")
        sub, invoice = await self._failed_sub()
        await invoice.update(payment_status="Paid")
        # Even if standing was not restored by the payment, the retry must not dun a paid account.
        await sub.update(billing_status="Past Due", dunning_attempts=2, last_dunning_date=None)
        await Subscription.cron_dunning_retry()
        sub = await Subscription.filter(id=sub.id).first()
        self.assertEqual(sub.billing_status, "Current")
        self.assertEqual(sub.dunning_attempts, 0)
        self.assertEqual(sub.state, "Active")


class TestPaidThrough(SubscriptionTestBase):
    """Cancelling ends the relationship, not the period: the one answer the hosting bridges ask."""

    async def test_time_left_in_the_period(self):
        sub = await self._make_sub()
        await sub.update(current_period_end=date.today() + timedelta(days=5))
        sub = await get_model("Subscription").filter(id=sub.id).first()
        self.assertTrue(await sub.is_paid_through())

    async def test_period_already_over(self):
        sub = await self._make_sub()
        await sub.update(current_period_end=date.today() - timedelta(days=1))
        sub = await get_model("Subscription").filter(id=sub.id).first()
        self.assertFalse(await sub.is_paid_through())

    async def test_no_period(self):
        sub = await self._make_sub()
        self.assertFalse(await sub.is_paid_through())
