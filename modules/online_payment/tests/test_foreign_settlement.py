# SPDX-License-Identifier: Apache-2.0
"""An online payment of a foreign-currency invoice settles it in full.

The capture used to reconcile the document-currency face amount against COMPANY-currency
residuals: a USD company's 250 EUR invoice at 1.10 (275 USD on the books) was matched for
250, read Partially Paid with 22.73 still due, and no exchange difference was booked.
The processor fee was booked at its EUR figure as if it were USD.
"""

from datetime import date, timedelta
import uuid

from fullfinity.engine.base import get_model

from fullfinity.modules.online_payment.tests.test_online_payment import OnlinePaymentTestBase


class TestOnlinePaymentForeignInvoice(OnlinePaymentTestBase):
    async def _eur_invoice(self, amount, rate):
        FinancialDocument = get_model("FinancialDocument")
        doc = await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.customer.id,
            company=self.company.id,
            journal=self.sale_journal.id,
            currency=self.eur.id,
            exchange_rate=rate,
            date=date.today(),
            due_date=date.today() + timedelta(days=30),
        )
        await doc.update(lines=[["create", {
            "description": "EUR item", "quantity": 1.0, "unit_price": amount,
            "account": self.income_account.id,
        }]])
        await doc.post()
        return await FinancialDocument.filter(id=doc.id).first()

    async def _capture(self, invoice, amount, fees=None):
        PaymentTransaction = get_model("PaymentTransaction")
        await self.integration_enabled.update(payment_journal=self.bank_journal.id)
        txn = await PaymentTransaction.create(
            integration=self.integration_enabled.id,
            financial_document=invoice.id,
            amount=amount,
            currency=self.eur.id,
            company=self.company.id,
            contact=self.customer.id,
            state="Pending",
        )
        await txn.process_gateway_response(
            status="captured", gateway_reference=f"gw_{uuid.uuid4().hex[:6]}", fees=fees
        )
        return await PaymentTransaction.filter(id=txn.id).first()

    async def test_full_payment_of_a_foreign_invoice_reads_paid(self):
        invoice = await self._eur_invoice(250.0, 1.10)
        await self._capture(invoice, 250.0)
        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        self.assertEqual(invoice.payment_status, "Paid")
        self.assertAlmostEqual(invoice.total_due, 0.0, places=2)

    async def test_rate_moved_since_the_invoice_books_the_difference_and_closes(self):
        """Invoiced at 1.20, paid at today's 1.10: a 25.00 realized loss, and Paid."""
        JournalEntryLine = get_model("JournalEntryLine")
        invoice = await self._eur_invoice(250.0, 1.20)
        await self._capture(invoice, 250.0)
        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        self.assertEqual(invoice.payment_status, "Paid")
        loss_lines = [
            l for l in await JournalEntryLine.filter(entry__state="Posted").all()
            if (l.label or "").startswith("Exchange loss") and invoice.number in (l.label or "")
            and l.debit > 0
        ]
        self.assertEqual(len(loss_lines), 1)
        self.assertAlmostEqual(loss_lines[0].debit, 25.0, places=2)

    async def test_processor_fee_is_booked_in_company_currency(self):
        """A 5 EUR fee at 1.10 costs 5.50 USD."""
        JournalEntryLine = get_model("JournalEntryLine")
        invoice = await self._eur_invoice(100.0, 1.10)
        txn = await self._capture(invoice, 100.0, fees=5.0)
        fee_lines = await JournalEntryLine.filter(
            label=f"Payment fee - {txn.reference}", entry__state="Posted"
        ).all()
        self.assertTrue(fee_lines, "the fee entry should be posted")
        self.assertAlmostEqual(sum(l.debit for l in fee_lines), 5.50, places=2)
        self.assertAlmostEqual(sum(l.credit for l in fee_lines), 5.50, places=2)

    async def test_a_fee_in_the_settlement_currency_is_booked_as_it_is(self):
        """Stripe reports its fee in the account's settlement currency (here the company's
        USD), not the payment's EUR: 3.00 USD costs 3.00 USD, not 3.30."""
        invoice = await self._eur_invoice(100.0, 1.10)
        PaymentTransaction = get_model("PaymentTransaction")
        await self.integration_enabled.update(payment_journal=self.bank_journal.id)
        txn = (await PaymentTransaction.create(
            integration=self.integration_enabled.id, financial_document=invoice.id, amount=100.0,
            currency=self.eur.id, company=self.company.id, contact=self.customer.id, state="Pending",
        ))[0]
        await txn.process_gateway_response(
            status="captured", gateway_reference=f"gw_{uuid.uuid4().hex[:6]}", fees=3.0,
            fee_currency="USD")
        fee_lines = await get_model("JournalEntryLine").filter(
            label=f"Payment fee - {txn.reference}", entry__state="Posted").all()
        self.assertAlmostEqual(sum(line.debit for line in fee_lines), 3.00, places=2)
