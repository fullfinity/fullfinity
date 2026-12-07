# SPDX-License-Identifier: Apache-2.0
"""One payment is booked once, and a payment taken is never silently left out of the books.

  * the browser's return and the provider's webhook report one capture a second apart; each
    read Pending from its own copy, so each posted a Payment and a fee;
  * an administrator could clear a captured transaction's Payment and set it back to Pending,
    and the reconciliation sweep then booked it again;
  * money received with no customer linked only logged a warning: the transaction read
    Captured with no Payment and nothing on screen;
  * an off-session charge the provider never answered was a decline, so the retry charged the
    card a second time under a new key;
  * a customer paying with a new card and the scheduled retry could both charge one invoice;
  * a charge from a job ran with no company, so it used another company's gateway account.

Run with:
    ./fullfinity-server -c config.yaml test --module online_payment -k test_payment_booked_once
"""
import uuid
from unittest.mock import patch

from fullfinity.engine.base import ConfigurationError, ValidationError, env_ctx, get_model

# ABSOLUTE: the runner loads a test file with no parent package.
from fullfinity.modules.online_payment.tests.test_online_payment import OnlinePaymentTestBase


class TestPaymentBookedOnce(OnlinePaymentTestBase):
    async def _txn(self, invoice=None, **vals):
        Txn = get_model("PaymentTransaction")
        defaults = dict(
            integration=self.integration_enabled.id, amount=invoice.total_due if invoice else 100.0,
            currency=self.usd.id, company=self.company.id, state="Pending",
            financial_document=invoice.id if invoice else None,
        )
        defaults.update(vals)
        txn = await Txn.create(**defaults)
        return await Txn.filter(id=txn[0].id).first()

    async def _payments_of(self, txn):
        return await get_model("Payment").filter(memo=f"Online payment - {txn.reference}").count()

    async def test_two_reports_of_one_capture_book_one_payment(self):
        """The return and the webhook each hold their own copy, read while it was Pending."""
        Txn = get_model("PaymentTransaction")
        invoice = await self.create_posted_invoice(amount=120.0)
        first = await self._txn(invoice, contact=self.customer.id, gateway_reference="gw_twice")
        second = await Txn.filter(id=first.id).bypass_cache().first()
        self.assertEqual(second.state, "Pending")

        await first.process_gateway_response(status="captured")
        await second.process_gateway_response(status="captured")

        self.assertEqual(await self._payments_of(first), 1)
        fresh = await Txn.filter(id=first.id).bypass_cache().first()
        self.assertEqual(fresh.state, "Captured")
        self.assertIsNotNone(fresh.payment_id)

    async def test_a_transaction_books_at_most_one_payment(self):
        invoice = await self.create_posted_invoice(amount=80.0)
        txn = await self._txn(invoice, contact=self.customer.id, gateway_reference="gw_unique")
        await txn.process_gateway_response(status="captured")
        other = await self._txn(contact=self.customer.id, state="Draft")
        with self.assertRaises(Exception):
            await get_model("PaymentTransaction").update([other], payment=txn.payment_id)
            await get_model("PaymentTransaction").flush("PaymentTransaction")

    async def test_a_booked_payment_cannot_be_set_back_or_unlinked(self):
        invoice = await self.create_posted_invoice(amount=60.0)
        txn = await self._txn(invoice, contact=self.customer.id, gateway_reference="gw_back")
        await txn.process_gateway_response(status="captured")
        txn = await get_model("PaymentTransaction").filter(id=txn.id).bypass_cache().first()
        with self.assertRaises(ValidationError):
            await txn.update(state="Pending")
        with self.assertRaises(ValidationError):
            await txn.update(payment=None)

    async def test_money_with_no_customer_shows_and_books_once_linked(self):
        Txn = get_model("PaymentTransaction")
        txn = await self._txn(gateway_reference="gw_nobody")
        await txn.process_gateway_response(status="captured")
        txn = await Txn.filter(id=txn.id).bypass_cache().first()
        self.assertEqual(txn.state, "Captured")
        self.assertIsNone(txn.payment_id)
        self.assertTrue(txn.booking_issue, "a capture that cannot be booked must say so")

        # The payments admin links the customer — the one term a not-booked payment opens.
        user = await self.role_user("online_payment_admin")
        await user.update(allowed_companies=[["link", [self.company.id]]], default_company=self.company.id)
        async with self.act_as_role("online_payment_admin"):
            await txn.update(contact=self.customer.id)
            result = await txn.action_book_payment()
        self.assertEqual(result["color"], "green")
        txn = await Txn.filter(id=txn.id).bypass_cache().first()
        self.assertIsNotNone(txn.payment_id)
        self.assertFalse(txn.booking_issue)
        self.assertEqual(await self._payments_of(txn), 1)


class TestOffSessionChargeIsNotRepeated(OnlinePaymentTestBase):
    async def _token(self):
        token = await get_model("PaymentToken").create(
            token_reference=f"pm_{uuid.uuid4().hex[:10]}", integration=self.integration_enabled.id,
            contact=self.customer.id, company=self.company.id, payment_method_type="card",
        )
        return await get_model("PaymentToken").filter(id=token[0].id).first()

    async def test_an_unanswered_charge_is_sent_again_as_itself(self):
        """A timeout is not a decline: the transaction stays Pending, and the next charge of the
        invoice sends that same attempt with its own key — the provider replays the answer."""
        Integration = get_model("Integration")
        Txn = get_model("PaymentTransaction")
        invoice = await self.create_posted_invoice(amount=50.0)
        token = await self._token()
        sent = []

        async def no_answer(self, transaction, token, amount):
            sent.append((transaction.id, transaction.idempotency_key, amount))
            return {"status": "pending", "gateway_reference": None, "error_message": "timed out"}

        with patch.object(Integration, "charge_saved_token", no_answer):
            first = await token.charge(50.0, financial_document=invoice, currency=self.usd)
            again = await token.charge(50.0, financial_document=invoice, currency=self.usd)

        self.assertEqual(first.state, "Pending")
        self.assertEqual(again.id, first.id)
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0], sent[1], "the retry must be the same attempt, under the same key")
        self.assertEqual(await Txn.filter(financial_document=invoice.id).count(), 1)

    async def test_a_paid_invoice_is_not_charged_again(self):
        Integration = get_model("Integration")
        invoice = await self.create_posted_invoice(amount=40.0)
        token = await self._token()
        calls = []

        async def captured(self, transaction, token, amount):
            calls.append(amount)
            return {"status": "captured", "gateway_reference": f"pi_{uuid.uuid4().hex[:8]}"}

        with patch.object(Integration, "charge_saved_token", captured):
            paid = await token.charge(40.0, financial_document=invoice, currency=self.usd)
            again = await token.charge(40.0, financial_document=invoice, currency=self.usd)
        self.assertEqual(calls, [40.0])
        self.assertEqual(again.id, paid.id)

    async def test_a_refused_setup_is_not_a_decline(self):
        Integration = get_model("Integration")
        invoice = await self.create_posted_invoice(amount=30.0)
        token = await self._token()

        async def refused(self, transaction, token, amount):
            raise ConfigurationError("the key was refused")

        with patch.object(Integration, "charge_saved_token", refused):
            with self.assertRaises(ConfigurationError):
                await token.charge(30.0, financial_document=invoice, currency=self.usd)
        txn = await get_model("PaymentTransaction").filter(
            financial_document=invoice.id).bypass_cache().first()
        self.assertEqual(txn.state, "Failed")
        self.assertIn("refused", txn.error_message)

    async def test_a_charge_runs_for_its_documents_company(self):
        """Credentials are per company; the jobs that charge select none."""
        Integration = get_model("Integration")
        invoice = await self.create_posted_invoice(amount=20.0)
        token = await self._token()
        seen = []

        async def captured(self, transaction, token, amount):
            seen.append(env_ctx.get().company_id)
            return {"status": "captured", "gateway_reference": f"pi_{uuid.uuid4().hex[:8]}"}

        with patch.object(Integration, "charge_saved_token", captured):
            await token.charge(20.0, financial_document=invoice, currency=self.usd)
        self.assertEqual(seen, [self.company.id])
