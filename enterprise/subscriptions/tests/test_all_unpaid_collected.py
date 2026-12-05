# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Collection settles EVERY unpaid invoice of a subscription, oldest first.

It used to collect only the newest one: with two unpaid invoices (a missed renewal and a
proration, or two missed periods) the older one was never retried or charged, and paying the
newest returned the subscription to good standing while the older one stayed open.

Run: ./fullfinity-server -c config.yaml test --module subscriptions -k all_unpaid_collected
"""
import uuid
from datetime import timedelta
from unittest import mock

from fullfinity.engine.base import company_today, get_model

from fullfinity.enterprise.subscriptions.tests.test_subscriptions import SubscriptionTestBase


class TestAllUnpaidCollected(SubscriptionTestBase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        # An online-payment integration whose charge raises unless a test answers for it.
        integration = await get_model("Integration").create(
            name="Collecting Gateway", integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"), enabled=True)
        cls.token = await get_model("PaymentToken").create(
            token_reference=f"tok_{uuid.uuid4().hex[:8]}", integration=integration.id,
            contact=cls.customer.id, company=cls.company.id,
            payment_method_type="card", state="Active", verification_status="Verified",
        )

    async def _two_unpaid(self):
        """A subscription in dunning owing two invoices: an OLDER one of 50 (dated yesterday,
        though raised second) and its declined first invoice of 100."""
        sub = await self._make_sub(auto_post=True, auto_charge=True, token=self.token)
        await sub.action_confirm()
        sub = await get_model("Subscription").filter(id=sub.id).first()
        self.assertEqual(sub.billing_status, "Past Due")
        newer = await get_model("FinancialDocument").filter(
            subscription__id=sub.id, type="Customer Invoice", state="Posted").first()
        older = await self._document(
            sub, "Customer Invoice", 50.0, await company_today(self.company.id) - timedelta(days=1))
        self.assertEqual([inv.id for inv in await sub._unpaid_invoices()], [older.id, newer.id])
        return sub, older, newer

    async def _document(self, sub, doc_type, amount, on=None):
        FinancialDocument = get_model("FinancialDocument")
        doc = await FinancialDocument.create(
            type=doc_type, contact=self.customer.id, company=self.company.id,
            journal=self.sale_journal.id, currency=self.usd.id,
            date=on or await company_today(self.company.id),
            reference=f"{sub.code} {doc_type} {amount}", subscription=sub.id,
        )
        await doc.update(lines=[["create", {
            "product": self.variant.id, "description": doc_type,
            "quantity": 1, "unit_price": amount, "account": self.income.id,
        }]])
        await doc.post()
        return await FinancialDocument.filter(id=doc.id).first()

    def _gateway(self, decline=()):
        """The provider: captures every charge except those for an invoice in `decline`, and
        each answer is applied as a real one is — a captured charge pays its invoice. Each charge
        is recorded as (invoice id, amount), in the order made."""
        charges = []

        async def answer(token, amount, financial_document=None, currency=None):
            charges.append((financial_document.id, round(float(amount), 2)))
            declined = financial_document.id in decline
            txn = (await get_model("PaymentTransaction").create(
                integration=token.integration_id, payment_token=token.id, is_off_session=True,
                contact=token.contact_id, company=token.company_id, amount=amount,
                currency=currency.id, financial_document=financial_document.id, state="Pending",
            ))[0]
            await txn.process_gateway_response(
                status="failed" if declined else "captured",
                gateway_reference=f"ref_{uuid.uuid4().hex[:8]}",
                error_message="Card declined" if declined else None, fees=0)
            return await get_model("PaymentTransaction").filter(id=txn.id).first()

        patch = mock.patch.object(
            get_model("PaymentToken"), "charge", mock.AsyncMock(side_effect=answer))
        return patch, charges

    async def _retry(self, sub):
        Subscription = get_model("Subscription")
        await sub.update(last_dunning_date=None)
        await Subscription.cron_dunning_retry()
        await self.run_jobs()
        return await Subscription.filter(id=sub.id).first()

    async def _status(self, doc):
        return (await get_model("FinancialDocument").filter(id=doc.id).first()).payment_status

    async def test_both_are_collected_oldest_first(self):
        sub, older, newer = await self._two_unpaid()
        patch, charges = self._gateway()
        with patch:
            sub = await self._retry(sub)
        self.assertEqual(charges, [(older.id, 50.0), (newer.id, 100.0)])
        self.assertEqual((await self._status(older), await self._status(newer)), ("Paid", "Paid"))
        self.assertEqual((sub.billing_status, sub.dunning_attempts), ("Current", 0))

    async def test_credit_pays_the_older_and_the_newer_is_charged(self):
        sub, older, newer = await self._two_unpaid()
        await self._document(sub, "Credit Note", 50.0)
        patch, charges = self._gateway()
        with patch:
            self.assertTrue(await sub.charge_overdue_now())
        self.assertEqual(charges, [(newer.id, 100.0)])
        self.assertEqual((await self._status(older), await self._status(newer)), ("Paid", "Paid"))
        sub = await get_model("Subscription").filter(id=sub.id).first()
        self.assertEqual(sub.billing_status, "Current")

    async def test_a_decline_on_the_second_keeps_the_first_paid_and_dunning_going(self):
        sub, older, newer = await self._two_unpaid()
        attempts = sub.dunning_attempts
        patch, charges = self._gateway(decline={newer.id})
        with patch:
            sub = await self._retry(sub)
        self.assertEqual(charges, [(older.id, 50.0), (newer.id, 100.0)])
        self.assertEqual(await self._status(older), "Paid")
        self.assertNotEqual(await self._status(newer), "Paid")
        self.assertEqual(sub.billing_status, "Past Due")
        self.assertEqual(sub.dunning_attempts, attempts + 1)

        # The next retry charges only what is still owed, and only then is it good standing.
        patch, charges = self._gateway()
        with patch:
            sub = await self._retry(sub)
        self.assertEqual(charges, [(newer.id, 100.0)])
        self.assertEqual((sub.billing_status, sub.dunning_attempts), ("Current", 0))

    async def test_paying_only_the_newest_is_not_good_standing(self):
        sub, older, newer = await self._two_unpaid()
        # The newer invoice is paid some other way (the link in the payment-failed email).
        await self._document(sub, "Credit Note", 100.0)
        await sub._pay_from_credit(newer)
        self.assertEqual(await self._status(newer), "Paid")
        sub = await get_model("Subscription").filter(id=sub.id).first()
        self.assertEqual(sub.billing_status, "Past Due")
        # Once the older one is paid too, it is.
        await self._document(sub, "Credit Note", 50.0)
        await sub._pay_from_credit(older)
        self.assertEqual(await self._status(older), "Paid")
        sub = await get_model("Subscription").filter(id=sub.id).first()
        self.assertEqual(sub.billing_status, "Current")
