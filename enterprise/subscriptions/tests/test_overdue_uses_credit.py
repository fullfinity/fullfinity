# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""An overdue invoice is paid from the subscription's credit before its card is charged again.

Only a NEW invoice used to be: the scheduled payment retry and the charge made when a customer
saves a new card charged an overdue invoice in full, while a credit raised during the unpaid
period (a downgrade's proration) sat unused beside it.

Run: ./fullfinity-server -c config.yaml test --module subscriptions -k overdue_uses_credit
"""
import uuid
from types import SimpleNamespace
from unittest import mock

from fullfinity.engine.base import company_today, get_model

from fullfinity.enterprise.subscriptions.tests.test_subscriptions import SubscriptionTestBase


class TestOverdueUsesCredit(SubscriptionTestBase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        # An online-payment integration whose charge raises: every real charge declines.
        integration = await get_model("Integration").create(
            name="Declining Gateway", integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"), enabled=True)
        cls.token = await get_model("PaymentToken").create(
            token_reference=f"tok_{uuid.uuid4().hex[:8]}", integration=integration.id,
            contact=cls.customer.id, company=cls.company.id,
            payment_method_type="card", state="Active", verification_status="Verified",
        )

    async def _overdue(self):
        """A subscription whose first invoice (100) was declined: Past Due, the invoice open."""
        sub = await self._make_sub(auto_post=True, auto_charge=True, token=self.token)
        await sub.action_confirm()
        sub = await get_model("Subscription").filter(id=sub.id).first()
        self.assertEqual(sub.billing_status, "Past Due")
        invoice = await get_model("FinancialDocument").filter(
            subscription__id=sub.id, type="Customer Invoice", state="Posted").first()
        self.assertAlmostEqual(invoice.total_due, 100.0)
        return sub, invoice

    async def _credit(self, sub, amount):
        """A posted credit note of the subscription, raised after its invoice went unpaid."""
        FinancialDocument = get_model("FinancialDocument")
        note = await FinancialDocument.create(
            type="Credit Note", contact=self.customer.id, company=self.company.id,
            journal=self.sale_journal.id, currency=self.usd.id,
            date=await company_today(self.company.id),
            reference=f"{sub.code} credit", subscription=sub.id,
        )
        await note.update(lines=[["create", {
            "product": self.variant.id, "description": "Downgrade credit",
            "quantity": 1, "unit_price": amount, "account": self.income.id,
        }]])
        await note.post()
        return await FinancialDocument.filter(id=note.id).first()

    def _captured(self):
        """A card charge the provider captures."""
        return mock.patch.object(
            get_model("PaymentToken"), "charge",
            mock.AsyncMock(return_value=SimpleNamespace(state="Captured")))

    @staticmethod
    def _amount(charge):
        """The amount a mocked `PaymentToken.charge` was asked for (the token comes first)."""
        return charge.await_args.args[1]

    async def _retry(self, sub):
        """The scheduled payment retry, due now."""
        Subscription = get_model("Subscription")
        await sub.update(last_dunning_date=None)
        await Subscription.cron_dunning_retry()
        await self.run_jobs()
        return await Subscription.filter(id=sub.id).first()

    async def _doc(self, doc):
        return await get_model("FinancialDocument").filter(id=doc.id).first()

    # ---------------------------------------------------------------- scheduled retry

    async def test_retry_credit_covering_the_invoice_pays_it_without_a_charge(self):
        sub, invoice = await self._overdue()
        note = await self._credit(sub, 100.0)
        with self._captured() as charge:
            sub = await self._retry(sub)
        charge.assert_not_called()
        self.assertEqual((await self._doc(invoice)).payment_status, "Paid")
        self.assertAlmostEqual((await self._doc(note)).total_due, 0.0)
        self.assertEqual((sub.state, sub.billing_status, sub.dunning_attempts),
                         ("Active", "Current", 0))

    async def test_retry_with_part_credit_charges_only_the_rest(self):
        sub, invoice = await self._overdue()
        await self._credit(sub, 60.0)
        with self._captured() as charge:
            sub = await self._retry(sub)
        charge.assert_awaited_once()
        self.assertAlmostEqual(self._amount(charge), 40.0)
        self.assertAlmostEqual((await self._doc(invoice)).total_due, 40.0)
        self.assertEqual(sub.billing_status, "Current")

    async def test_retry_without_credit_charges_the_whole_invoice(self):
        sub, _invoice = await self._overdue()
        with self._captured() as charge:
            sub = await self._retry(sub)
        charge.assert_awaited_once()
        self.assertAlmostEqual(self._amount(charge), 100.0)
        self.assertEqual(sub.billing_status, "Current")

    async def test_a_declined_retry_after_part_credit_does_not_use_the_credit_twice(self):
        sub, invoice = await self._overdue()
        note = await self._credit(sub, 60.0)
        sub = await self._retry(sub)      # the card still declines
        sub = await self._retry(sub)      # and again
        self.assertNotEqual(sub.billing_status, "Current")
        self.assertAlmostEqual((await self._doc(invoice)).total_due, 40.0)
        self.assertAlmostEqual((await self._doc(note)).total_due, 0.0)

    # ---------------------------------------------------------------- a new card saved

    async def test_new_card_credit_covering_the_invoice_settles_it_without_a_charge(self):
        sub, invoice = await self._overdue()
        await self._credit(sub, 100.0)
        with self._captured() as charge:
            self.assertTrue(await sub.charge_overdue_now())
        charge.assert_not_called()
        self.assertEqual((await self._doc(invoice)).payment_status, "Paid")
        sub = await get_model("Subscription").filter(id=sub.id).first()
        self.assertEqual(sub.billing_status, "Current")

    async def test_new_card_with_part_credit_charges_only_the_rest(self):
        sub, invoice = await self._overdue()
        await self._credit(sub, 60.0)
        with self._captured() as charge:
            self.assertTrue(await sub.charge_overdue_now())
        charge.assert_awaited_once()
        self.assertAlmostEqual(self._amount(charge), 40.0)
        self.assertAlmostEqual((await self._doc(invoice)).total_due, 40.0)

    async def test_new_card_without_credit_charges_the_whole_invoice(self):
        sub, _invoice = await self._overdue()
        with self._captured() as charge:
            self.assertTrue(await sub.charge_overdue_now())
        charge.assert_awaited_once()
        self.assertAlmostEqual(self._amount(charge), 100.0)
