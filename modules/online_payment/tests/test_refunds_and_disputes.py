# SPDX-License-Identifier: Apache-2.0
"""Refunds are booked once each, by the provider's id, and reversed when they fail; a dispute
holds the money on the customer's account until it is decided; a fee reported after the
capture is booked once.

  * a refund made in the provider's dashboard was booked from the charge's running total
    (with no id) and again from its own event — revenue and tax reversed twice;
  * a refund that failed after it was booked stayed booked;
  * a card dispute was booked as a refund with a credit note the moment it opened, and a won
    dispute was never booked back;
  * a refund the provider paid out but that could not be booked rolled back without a trace.

Run with:
    ./fullfinity-server -c config.yaml test --module online_payment -k test_refunds_and_disputes
"""
import uuid
from unittest import mock

from fullfinity.engine.base import get_model

# ABSOLUTE: the runner loads a test file with no parent package.
from fullfinity.modules.online_payment.tests.test_online_payment import OnlinePaymentTestBase


class TestRefundsAndDisputes(OnlinePaymentTestBase):
    async def _captured(self, amount=100.0):
        Txn = get_model("PaymentTransaction")
        await self.integration_enabled.update(payment_journal=self.bank_journal.id)
        invoice = await self.create_posted_invoice(amount=amount)
        txn = (await Txn.create(
            integration=self.integration_enabled.id, financial_document=invoice.id,
            amount=invoice.total_due, currency=self.usd.id, company=self.company.id,
            contact=self.customer.id, state="Pending",
        ))[0]
        await txn.process_gateway_response(status="captured", gateway_reference=f"gw_{uuid.uuid4().hex[:8]}")
        return await Txn.filter(id=txn.id).bypass_cache().first()

    async def _fresh(self, txn):
        return await get_model("PaymentTransaction").filter(id=txn.id).bypass_cache().first()

    async def _refunds(self, txn):
        return await get_model("PaymentRefund").filter(transaction=txn.id).all()

    async def test_a_refund_reported_by_total_then_by_id_is_booked_once(self):
        txn = await self._captured()
        await txn.process_gateway_response(status="refunded", refunded_total=30.0)
        txn = await self._fresh(txn)
        await txn.process_gateway_response(
            status="refunded", refunds=[{"reference": "re_dash", "amount": 30.0, "status": "succeeded"}])
        refunds = await self._refunds(txn)
        self.assertEqual(len(refunds), 1)
        self.assertEqual(refunds[0].gateway_reference, "re_dash")

    async def test_the_same_refund_reported_twice_is_booked_once(self):
        txn = await self._captured()
        report = [{"reference": "re_twice", "amount": 25.0, "status": "succeeded"}]
        await txn.process_gateway_response(status="refunded", refunds=report)
        await (await self._fresh(txn)).process_gateway_response(status="refunded", refunds=report)
        self.assertEqual(len(await self._refunds(txn)), 1)
        self.assertEqual((await self._fresh(txn)).state, "Partially Refunded")

    async def test_a_refund_that_fails_is_reversed(self):
        txn = await self._captured()
        await txn.process_gateway_response(
            status="refunded", refunds=[{"reference": "re_fail", "amount": 40.0, "status": "pending"}])
        txn = await self._fresh(txn)
        self.assertEqual(txn.state, "Partially Refunded")
        await txn.process_gateway_response(
            status="refunded", refunds=[{"reference": "re_fail", "amount": 40.0, "status": "failed"}])
        txn = await self._fresh(txn)
        refund = (await self._refunds(txn))[0]
        await refund.fetch_related("payment", "credit_notes")
        self.assertEqual(refund.state, "Failed")
        self.assertEqual(refund.payment.state, "Cancelled")
        self.assertTrue(all(note.state == "Cancelled" for note in refund.credit_notes))
        self.assertEqual(txn.state, "Captured")
        self.assertAlmostEqual(float(txn.refunded_amount), 0.0, places=2)
        self.assertAlmostEqual(await txn.refundable_amount(), float(txn.amount), places=2)

    async def test_a_dispute_holds_the_money_until_it_is_won(self):
        txn = await self._captured(amount=80.0)
        Dispute = get_model("PaymentDispute")
        await txn.process_gateway_response(status="pending", dispute={
            "reference": "dp_won", "amount": 80.0, "fee": 15.0, "status": "Open"})
        txn = await self._fresh(txn)
        self.assertEqual(txn.state, "Captured", "the sale stands while the dispute is decided")
        self.assertFalse(await self._refunds(txn), "a dispute is not a refund")
        dispute = await Dispute.filter(transaction=txn.id).first()
        self.assertEqual(dispute.state, "Open")
        await dispute.fetch_related("opening_entry", "opening_entry__lines", "opening_entry__lines__account")
        receivable = [l for l in dispute.opening_entry.lines if l.account.type == "Receivable"]
        self.assertAlmostEqual(sum(l.debit for l in receivable), 80.0, places=2)

        # Reported again (funds_withdrawn after created): nothing more is booked.
        await txn.process_gateway_response(status="pending", dispute={
            "reference": "dp_won", "amount": 80.0, "fee": 15.0, "status": "Open"})
        self.assertEqual(await Dispute.filter(transaction=txn.id).count(), 1)

        await (await self._fresh(txn)).process_gateway_response(status="pending", dispute={
            "reference": "dp_won", "amount": 80.0, "fee": 15.0, "status": "Won"})
        dispute = await Dispute.filter(id=dispute.id).bypass_cache().first()
        self.assertEqual(dispute.state, "Won")
        await dispute.fetch_related("opening_entry", "opening_entry__lines", "opening_entry__lines__account")
        line = next(l for l in dispute.opening_entry.lines if l.account.type == "Receivable")
        self.assertAlmostEqual(float(line.amount_residual), 0.0, places=2,
                               msg="the receivable the dispute opened is closed when it is won")

    async def test_a_lost_dispute_is_written_off(self):
        txn = await self._captured(amount=60.0)
        await txn.process_gateway_response(status="pending", dispute={
            "reference": "dp_lost", "amount": 60.0, "fee": 0.0, "status": "Open"})
        await (await self._fresh(txn)).process_gateway_response(status="pending", dispute={
            "reference": "dp_lost", "amount": 60.0, "fee": 0.0, "status": "Lost"})
        dispute = await get_model("PaymentDispute").filter(transaction=txn.id).first()
        self.assertEqual(dispute.state, "Lost")
        await dispute.fetch_related("closing_entry", "closing_entry__lines", "closing_entry__lines__account")
        expense = [l for l in dispute.closing_entry.lines if l.debit > 0]
        self.assertTrue(expense and expense[0].account.type in ("Expense", "Finance Cost", "Other Expense"),
                        [l.account.type for l in expense])

    async def test_a_fee_reported_later_is_booked_once(self):
        Integration = get_model("Integration")
        txn = await self._captured()

        async def reports(self):
            return True

        async def fee(self, transaction):
            return {"fee": 3.2, "currency": "USD"}

        with mock.patch.object(Integration, "fee_reported_later", reports), \
                mock.patch.object(Integration, "fetch_transaction_fee", fee):
            await txn.fetch_fee_job()
            await txn.fetch_fee_job()
        lines = await get_model("JournalEntryLine").filter(
            label=f"Payment fee - {txn.reference}", entry__state="Posted").all()
        self.assertAlmostEqual(sum(l.debit for l in lines), 3.2, places=2)

    async def test_a_paid_out_refund_that_cannot_be_booked_is_retried(self):
        Integration = get_model("Integration")
        Txn = get_model("PaymentTransaction")
        txn = await self._captured()

        async def refund(self, transaction, amount=None):
            return {"success": True, "refund_reference": "re_later"}

        async def broken(self, *args, **kwargs):
            raise RuntimeError("the period is locked")

        with mock.patch.object(Integration, "refund_transaction", refund), \
                mock.patch.object(Txn, "_record_refund", broken):
            result = await txn.action_refund(10.0)
        self.assertEqual(result["color"], "orange")
        self.assertFalse(await self._refunds(txn))
        await self.run_jobs()
        refunds = await self._refunds(txn)
        self.assertEqual([r.gateway_reference for r in refunds], ["re_later"])
