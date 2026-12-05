# SPDX-License-Identifier: Apache-2.0
"""Refunding an online payment in parts books each part.

A partial refund used to go back to the card and leave the books as they were: the invoice
fully paid, no credit note, only a server-log warning. Every refund — from the Refund button
or reported by the provider — now records an outgoing payment and a credit note for its
amount (tax apportioned by the invoice's own lines), reconciled to each other, up to what
was captured.

Run with:
    ./fullfinity-server -c config.yaml test --module online_payment -k test_partial_refunds
"""
from contextlib import contextmanager
from datetime import date, timedelta
from unittest import mock
import uuid

from fullfinity.engine.base import UserError, get_model

# ABSOLUTE: the runner loads a test file with no parent package.
from fullfinity.modules.online_payment.tests.test_online_payment import OnlinePaymentTestBase


class TestPartialRefunds(OnlinePaymentTestBase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        unique = uuid.uuid4().hex[:6]
        Tax = get_model("Tax")
        cls.vat_standard = await Tax.create(name=f"Refund Std {unique}", rate=20.0, applies_on="Both")
        cls.vat_reduced = await Tax.create(name=f"Refund Red {unique}", rate=5.0, applies_on="Both")
        tax_account = await get_model("Account").create(
            name=f"VAT Refund Test {unique}", code=f"2231-{unique}", type="Current Liability",
        )
        for tax in (cls.vat_standard, cls.vat_reduced):
            await get_model("TaxDistribution").create(
                tax=tax.id, account=tax_account.id, refund_account=tax_account.id, percentage=100.0,
            )

    # --- fixtures -----------------------------------------------------------------------

    async def _invoice(self, lines, currency=None, rate=None):
        """A posted invoice of `lines` — (net amount, [taxes]) each."""
        FinancialDocument = get_model("FinancialDocument")
        vals = dict(
            type="Customer Invoice", contact=self.customer.id, company=self.company.id,
            journal=self.sale_journal.id, currency=(currency or self.usd).id,
            date=date.today(), due_date=date.today() + timedelta(days=30),
        )
        if rate:
            vals["exchange_rate"] = rate
        doc = await FinancialDocument.create(**vals)
        await doc.update(lines=[["create", {
            "description": f"Item {index}", "quantity": 1.0, "unit_price": amount,
            "account": self.income_account.id, "taxes": [["set", [tax.id for tax in taxes]]],
        }] for index, (amount, taxes) in enumerate(lines, start=1)])
        await doc.post()
        return await FinancialDocument.filter(id=doc.id).first()

    async def _captured(self, invoice, amount=None, currency=None):
        PaymentTransaction = get_model("PaymentTransaction")
        await self.integration_enabled.update(payment_journal=self.bank_journal.id)
        txn = await PaymentTransaction.create(
            integration=self.integration_enabled.id,
            financial_document=invoice.id if invoice else None,
            amount=amount if amount is not None else invoice.total_amount,
            currency=(currency or self.usd).id, company=self.company.id,
            contact=self.customer.id, state="Pending",
        )
        await txn.process_gateway_response(status="captured", gateway_reference=f"gw_{uuid.uuid4().hex[:8]}")
        return await PaymentTransaction.filter(id=txn.id).first()

    @contextmanager
    def _provider(self):
        """A provider that refunds whatever it is asked to, each refund with its own id."""
        calls = []

        async def refund(integration, transaction, amount=None):
            calls.append(amount)
            return {"success": True, "refund_reference": f"re_{uuid.uuid4().hex[:10]}"}

        with mock.patch.object(get_model("Integration"), "refund_transaction", refund):
            yield calls

    async def _reload(self, record):
        return await type(record).filter(id=record.id).first()

    async def _refunds(self, txn):
        return await get_model("PaymentRefund").filter(transaction=txn.id).order_by("id ASC").prefetch_related(
            "payment", "credit_notes",
        ).all()

    async def _assert_refund_booked(self, refund, amount):
        """One refund: an outgoing payment and credit notes for `amount`, settling each other."""
        self.assertAlmostEqual(float(refund.amount), amount, places=2)
        self.assertIsNotNone(refund.payment, "no refund payment was recorded")
        self.assertEqual(refund.payment.type, "Send")
        self.assertEqual(refund.payment.state, "Posted")
        self.assertAlmostEqual(float(refund.payment.total_amount), amount, places=2)
        notes = refund.credit_notes or []
        self.assertTrue(notes, "no credit note was raised")
        self.assertAlmostEqual(sum(float(note.total_amount) for note in notes), amount, places=2)
        for note in notes:
            note = await self._reload(note)
            self.assertEqual(note.type, "Credit Note")
            self.assertEqual(note.state, "Posted")
            self.assertAlmostEqual(float(note.total_due), 0.0, places=2,
                                   msg="the refund payment does not settle the credit note")
        self.assertAlmostEqual(await refund.payment.unallocated_amount(), 0.0, places=2)

    # --- tests --------------------------------------------------------------------------

    async def test_one_partial_refund_books_a_payment_and_a_credit_note(self):
        invoice = await self._invoice([(100.0, [self.vat_standard])])  # 120.00
        txn = await self._captured(invoice)
        with self._provider() as calls:
            result = await txn.action_refund(50.0)
        self.assertEqual(calls, [50.0])
        self.assertEqual(result["type"], "notify")

        txn = await self._reload(txn)
        self.assertEqual(txn.state, "Partially Refunded")
        self.assertAlmostEqual(float(txn.refunded_amount), 50.0, places=2)
        self.assertAlmostEqual(await txn.refundable_amount(), 70.0, places=2)
        refunds = await self._refunds(txn)
        self.assertEqual(len(refunds), 1)
        await self._assert_refund_booked(refunds[0], 50.0)
        self.assertEqual(refunds[0].credit_notes[0].source_document, invoice.number)

        # The payment that was received stands, and the invoice stays settled by it.
        await txn.fetch_related("payment")
        self.assertEqual(txn.payment.state, "Posted")
        invoice = await self._reload(invoice)
        self.assertAlmostEqual(float(invoice.total_due), 0.0, places=2)
        self.assertEqual(invoice.payment_status, "Paid")

    async def test_two_partial_refunds_then_the_rest(self):
        invoice = await self._invoice([(100.0, [self.vat_standard]), (50.0, [self.vat_reduced])])  # 172.50
        txn = await self._captured(invoice)
        with self._provider() as calls:
            await txn.action_refund(50.0)
            await txn.action_refund(30.0)
            txn = await self._reload(txn)
            self.assertEqual(txn.state, "Partially Refunded")
            await txn.action_refund()  # all that is left
        self.assertEqual(calls, [50.0, 30.0, 92.5])

        txn = await self._reload(txn)
        self.assertEqual(txn.state, "Refunded")
        self.assertAlmostEqual(float(txn.refunded_amount), 172.5, places=2)
        refunds = await self._refunds(txn)
        for refund, amount in zip(refunds, (50.0, 30.0, 92.5)):
            await self._assert_refund_booked(refund, amount)
        notes = [note for refund in refunds for note in refund.credit_notes]
        # Together the credit notes take back the whole sale, and its tax to the cent or two
        # that rounding three notes separately can move.
        self.assertAlmostEqual(sum(float(n.total_amount) for n in notes), float(invoice.total_amount), places=2)
        self.assertLessEqual(abs(sum(float(n.total_tax) for n in notes) - float(invoice.total_tax)), 0.021)

        with self.assertRaises(UserError):
            await txn.action_refund(1.0)

    async def test_more_than_the_remainder_is_refused_before_the_provider_is_asked(self):
        invoice = await self._invoice([(100.0, [self.vat_standard])])  # 120.00
        txn = await self._captured(invoice)
        with self._provider() as calls:
            await txn.action_refund(100.0)
            txn = await self._reload(txn)
            with self.assertRaises(UserError) as caught:
                await txn.action_refund(20.01)
            with self.assertRaises(UserError):
                await txn.action_refund(0.0)
        self.assertEqual(calls, [100.0], "the provider was asked to refund more than is left")
        self.assertIn("20.00", str(caught.exception))
        txn = await self._reload(txn)
        self.assertAlmostEqual(float(txn.refunded_amount), 100.0, places=2)

    async def test_tax_is_apportioned_by_the_invoices_own_lines_and_rates(self):
        # 100 @ 20% + 50 @ 5% = 150 net, 22.50 tax, 172.50. Half of it back:
        invoice = await self._invoice([(100.0, [self.vat_standard]), (50.0, [self.vat_reduced])])
        txn = await self._captured(invoice)
        with self._provider():
            await txn.action_refund(86.25)
        note = (await self._refunds(txn))[0].credit_notes[0]
        note = await get_model("FinancialDocument").filter(id=note.id).prefetch_related(
            "lines", "lines__taxes").first()
        self.assertAlmostEqual(float(note.total_amount), 86.25, places=2)
        self.assertAlmostEqual(float(note.subtotal), 75.0, places=2)
        self.assertAlmostEqual(float(note.total_tax), 11.25, places=2)
        by_tax = {
            tuple(sorted(tax.id for tax in line.taxes)): float(line.subtotal)
            for line in note.lines if line.display_type == "Product"
        }
        self.assertAlmostEqual(by_tax[(self.vat_standard.id,)], 50.0, places=2)
        self.assertAlmostEqual(by_tax[(self.vat_reduced.id,)], 25.0, places=2)
        for line in note.lines:
            self.assertEqual(line.account_id, self.income_account.id)
            self.assertIsNone(line.product_id, "a refund of money must not read as goods returned")

    async def test_an_amount_the_taxes_cannot_reach_still_credits_exactly_the_refund(self):
        # 20% on whole cents cannot total every amount (net 8.37 → 10.04, net 8.38 → 10.06).
        invoice = await self._invoice([(100.0, [self.vat_standard])])
        txn = await self._captured(invoice)
        with self._provider():
            await txn.action_refund(10.05)
        refund = (await self._refunds(txn))[0]
        await self._assert_refund_booked(refund, 10.05)

    async def test_a_foreign_currency_invoice_is_refunded_in_its_own_currency(self):
        FinancialDocument = get_model("FinancialDocument")
        invoice = await self._invoice([(250.0, [])], currency=self.eur, rate=1.10)
        txn = await self._captured(invoice, currency=self.eur)
        with self._provider():
            await txn.action_refund(100.0)
        refund = (await self._refunds(txn))[0]
        await self._assert_refund_booked(refund, 100.0)
        self.assertEqual(refund.payment.currency_id, self.eur.id)
        note = await FinancialDocument.filter(id=refund.credit_notes[0].id).first()
        self.assertEqual(note.currency_id, self.eur.id)
        self.assertAlmostEqual(float(note.total_amount), 100.0, places=2)
        invoice = await self._reload(invoice)
        self.assertAlmostEqual(float(invoice.total_due), 0.0, places=2)

    async def test_a_refund_the_provider_reports_ends_in_the_same_books(self):
        invoice = await self._invoice([(100.0, [self.vat_standard])])  # 120.00
        txn = await self._captured(invoice)
        with self._provider():
            await txn.action_refund(50.0)
        booked = (await self._refunds(txn))[0]

        # The provider's notification of that same refund books nothing more — by its id,
        # or by the payment's refunded total.
        await txn.process_gateway_response(
            status="refunded", refund_amount=50.0, refund_reference=booked.gateway_reference)
        await txn.process_gateway_response(status="refunded", refunded_total=50.0)
        self.assertEqual(len(await self._refunds(txn)), 1)

        # A refund made in the provider's dashboard: its own amount, booked like the button's.
        await txn.process_gateway_response(status="refunded", refund_amount=30.0, refund_reference="re_dash")
        txn = await self._reload(txn)
        self.assertEqual(txn.state, "Partially Refunded")
        refunds = await self._refunds(txn)
        self.assertEqual(len(refunds), 2)
        await self._assert_refund_booked(refunds[1], 30.0)

        # "Refunded" with no amount is the whole of what is left.
        await txn.process_gateway_response(status="refunded")
        txn = await self._reload(txn)
        self.assertEqual(txn.state, "Refunded")
        refunds = await self._refunds(txn)
        await self._assert_refund_booked(refunds[2], 40.0)

    async def test_a_refund_of_a_capture_never_booked_credits_the_invoice(self):
        """The provider reports a refund of a payment whose capture never reached us: no money
        was booked as received, so none goes out — the credit note closes the invoice."""
        PaymentTransaction = get_model("PaymentTransaction")
        invoice = await self._invoice([(100.0, [self.vat_standard])])  # 120.00
        txn = (await PaymentTransaction.create(
            integration=self.integration_enabled.id, financial_document=invoice.id, amount=120.0,
            currency=self.usd.id, company=self.company.id, contact=self.customer.id, state="Pending",
        ))[0]
        await txn.process_gateway_response(status="refunded", gateway_reference="gw_unseen")
        txn = await self._reload(txn)
        self.assertEqual(txn.state, "Refunded")
        refund = (await self._refunds(txn))[0]
        self.assertIsNone(refund.payment)
        self.assertEqual(len(refund.credit_notes), 1)
        invoice = await self._reload(invoice)
        self.assertAlmostEqual(float(invoice.total_due), 0.0, places=2)

    async def test_a_prepayment_not_yet_invoiced_is_returned_against_itself(self):
        txn = await self._captured(None, amount=100.0)
        await txn.fetch_related("payment")
        with self._provider():
            await txn.action_refund(40.0)
        refund = (await self._refunds(txn))[0]
        self.assertFalse(refund.credit_notes, "no sale was booked, so none is taken back")
        self.assertAlmostEqual(await refund.payment.unallocated_amount(), 0.0, places=2)
        payment = await self._reload(txn.payment)
        self.assertAlmostEqual(await payment.unallocated_amount(), 60.0, places=2)

    async def test_the_accounting_payment_leads_to_its_transaction_and_its_refund(self):
        invoice = await self._invoice([(100.0, [self.vat_standard])])
        txn = await self._captured(invoice)
        Payment = get_model("Payment")
        payment = await Payment.filter(id=txn.payment_id).first()
        self.assertEqual(payment.online_transaction.id, txn.id)
        self.assertTrue(payment.online_refundable)

        opened = await payment.action_refund_online()
        self.assertEqual(opened["model"], "RefundPaymentWizard")
        Wizard = get_model("RefundPaymentWizard")
        defaults = await Wizard._default_get(opened["ctx"])
        self.assertAlmostEqual(float(defaults["amount"]), 120.0, places=2)
        wizard = await Wizard.new({"transaction": txn.id, "amount": 20.0})
        with self._provider():
            await wizard.action_confirm()

        txn = await self._reload(txn)
        self.assertAlmostEqual(float(txn.refunded_amount), 20.0, places=2)
        refund = (await self._refunds(txn))[0]
        refund_payment = await Payment.filter(id=refund.payment_id).first()
        self.assertEqual(refund_payment.online_transaction.id, txn.id)
        self.assertFalse(refund_payment.online_refundable, "a refund is not itself refunded")
