# SPDX-License-Identifier: Apache-2.0
"""
A payment's Invoices button must open what it settled.

`get_action(model="FinancialDocument", …)` resolves to the FIRST WindowAction on that
model and ANDs its own filter on top — `Q(type='Customer Invoice')`. A vendor payment
settles a Vendor Bill, so its button traced the right document and then had it filtered
straight back out, opening an empty list every time.

Run with:
    ./fullfinity-server -c config.yaml test --module invoicing -k "test_payment_invoices_button"
"""

from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.modules.invoicing.tests.test_payment_workflow import PaymentTestBase


class TestPaymentInvoicesButton(PaymentTestBase):
    async def _rows_behind(self, action):
        from fullfinity.engine.Q import D, Q
        from fullfinity.engine.q_expression_utils import eval_q

        if action.get("record_id"):
            return [action["record_id"]]
        expr = action.get("global_filter")
        if not expr:
            return None
        q = eval_q(expr, {"__builtins__": {}, "Q": Q, "D": D}) if isinstance(expr, str) else expr
        return await get_model("FinancialDocument").filter(q).values_list("id", flat=True).all()

    async def _pay(self, document):
        RecordPaymentWizard = get_model("RecordPaymentWizard")
        wizard = await RecordPaymentWizard.new(
            {
                "financial_document": document.id,
                "amount": document.total_due,
                "date": date.today(),
                "journal": self.bank_journal.id,
                "currency": self.usd.id,
                "invoice_number": document.number,
                "amount_due": document.total_due,
                "invoice_total": document.total_amount,
            }
        )
        await wizard.action_confirm()

    async def test_vendor_payment_opens_the_bill_it_settled(self):
        """The document type the payment settled is not the one the button assumed."""
        Payment = get_model("Payment")

        bill = await self._create_posted_bill(total_line_amount=500.0)
        await self._pay(bill)

        payment = await Payment.filter(contact=self.vendor.id, state="Posted").last()
        self.assertIsNotNone(payment, "the wizard posted a payment for the vendor")

        action = await payment.action_view_invoices()
        rows = await self._rows_behind(action)
        self.assertIn(bill.id, rows, "a vendor payment must open the bill it paid")

    async def test_customer_payment_opens_the_invoice_it_settled(self):
        Payment = get_model("Payment")

        invoice = await self._create_posted_invoice(total_line_amount=1000.0)
        await self._pay(invoice)

        payment = await Payment.filter(contact=self.customer.id, state="Posted").last()
        self.assertIsNotNone(payment)

        action = await payment.action_view_invoices()
        rows = await self._rows_behind(action)
        self.assertIn(invoice.id, rows)
