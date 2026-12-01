# SPDX-License-Identifier: Apache-2.0
"""A realised exchange difference is stated to the company currency's own precision.

The difference is two rounded valuations of the same foreign amount subtracted, and a float
subtraction of two rounded figures is not itself rounded: 11.01 - 11.00 is
0.009999999999999787. That remainder was posted as-is, so the ledger carried exchange
gain/loss lines like 0.3949999999999818 and 3.588999999999942 — on a Bahraini (three-decimal
dinar) company every one of them, and the balance sheet built from them drifted off by a
fils-rounding at a time.

Run:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_exchange_difference_precision
"""
from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.modules.invoicing.tests.test_payment_workflow import PaymentTestBase


class TestExchangeDifferencePrecision(PaymentTestBase):
    async def test_difference_is_rounded_to_the_company_currency(self):
        Reconciliation = get_model("Reconciliation")
        # Three-decimal currency (dinar): 110.395 - 110.000 is 0.394999999999996 as floats.
        diff = await Reconciliation.realized_difference(100.0, 1.10395, 1.10, 0.001)
        self.assertEqual(diff, 0.395)
        # Two-decimal currency: 1103.95 - 1100.00 is 3.9500000000000455 as floats.
        diff = await Reconciliation.realized_difference(1000.0, 1.10395, 1.10, 0.01)
        self.assertEqual(diff, 3.95)
        # Zero-decimal currency (yen): no fractional part survives at all.
        diff = await Reconciliation.realized_difference(1000.0, 1.1006, 1.10, 1.0)
        self.assertEqual(diff, 1.0)

    async def test_posted_exchange_line_carries_no_float_noise(self):
        # 10.00 EUR booked at 1.10 = 11.00 USD, paid at 1.101 = 11.01 USD: a 0.01 gain.
        invoice = await self._create_posted_invoice(total_line_amount=10.0, tax=False, currency=self.eur)
        wizard = await get_model("RecordPaymentWizard").new({
            "financial_document": invoice.id, "amount": 10.0, "date": date.today(),
            "journal": self.bank_journal.id, "currency": self.eur.id, "exchange_rate": 1.101,
            "invoice_number": invoice.number, "amount_due": 10.0, "invoice_total": invoice.total_amount,
        })
        await wizard.action_confirm()

        payment = await get_model("Payment").filter(financial_document=invoice.id, state="Posted").first()
        lines = await get_model("JournalEntryLine").filter(entry=payment.entry_id).all()
        fx = [l for l in lines if l.label and l.label.startswith("Exchange ")]
        self.assertEqual(len(fx), 1, [l.label for l in lines])
        # Exactly the cent — not 0.009999999999999787.
        self.assertEqual(fx[0].credit, 0.01)
        self.assertEqual(fx[0].debit, 0.0)
        # And the entry balances to the cent with the rounded leg.
        self.assertEqual(round(sum(l.debit for l in lines) - sum(l.credit for l in lines), 9), 0.0)
