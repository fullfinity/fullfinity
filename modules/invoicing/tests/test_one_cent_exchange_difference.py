# SPDX-License-Identifier: Apache-2.0
"""A one-cent exchange difference is still a difference.

Settling a foreign document at a rate that moves its value by exactly one cent: the payment
entry's cash leg and receivable leg differ by 0.01, and the gain/loss line that closes it was
only added when the difference was GREATER than a cent. Subtracting two rounded figures gives
0.00999…, so the entry was refused as unbalanced ("Debit: 64.91, Credit: 64.9") and the
customer's payment could not be recorded at all. Applying a posted payment to a document had
the same threshold, and there the cent was left stranded on the control account. Found by the
simulated-company run (tests/simulated_company.py).

Run:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_one_cent_exchange_difference
"""
from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.modules.invoicing.tests.test_payment_workflow import PaymentTestBase


class TestOneCentExchangeDifference(PaymentTestBase):
    async def test_wizard_books_a_one_cent_difference(self):
        # 10.00 EUR at the document's 1.10 = 11.00 USD; paid at 1.101 = 11.01 USD.
        invoice = await self._create_posted_invoice(total_line_amount=10.0, tax=False, currency=self.eur)
        self.assertAlmostEqual(invoice.exchange_rate, 1.10, places=6)
        wizard = await get_model("RecordPaymentWizard").new({
            "financial_document": invoice.id, "amount": 10.0, "date": date.today(),
            "journal": self.bank_journal.id, "currency": self.eur.id, "exchange_rate": 1.101,
            "invoice_number": invoice.number, "amount_due": 10.0, "invoice_total": invoice.total_amount,
        })
        await wizard.action_confirm()

        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        self.assertEqual(invoice.payment_status, "Paid")
        payment = await get_model("Payment").filter(financial_document=invoice.id, state="Posted").first()
        lines = await get_model("JournalEntryLine").filter(entry=payment.entry_id).all()
        self.assertAlmostEqual(sum(l.debit for l in lines), sum(l.credit for l in lines), places=2)
        self.assertAlmostEqual(sum(l.debit for l in lines), 11.01, places=2)
