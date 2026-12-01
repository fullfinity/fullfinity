# SPDX-License-Identifier: Apache-2.0
"""Applying a credit note: what it leaves behind, and what the invoice's Payment History
row points at.

The application used to match the two documents directly *and* post its own entry between
their receivable accounts. That entry stayed unmatched, so a $200 application left $400 of
residual behind — which the contact then saw as available credit — and the history row had
no payment behind it, so its "View Payment" action reported that none existed.
"""

from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.modules.invoicing.tests.test_payment_workflow import PaymentTestBase


class TestCreditApplicationHistory(PaymentTestBase):
    async def _posted_credit_note(self, amount=200.0):
        FinancialDocument = get_model("FinancialDocument")
        cn = await FinancialDocument.create(
            type="Credit Note",
            contact=self.customer.id,
            journal=self.sale_journal.id,
            company=self.company.id,
            currency=self.usd.id,
            date=date.today(),
            due_date=date.today(),
        )
        await cn.update(
            lines=[
                [
                    "create",
                    {
                        "description": "Return",
                        "quantity": 1.0,
                        "unit_price": amount,
                        "account": self.income_account.id,
                    },
                ]
            ]
        )
        await cn.post()
        return await FinancialDocument.filter(id=cn.id).first()

    async def _apply_credit(self, target, credit, amount):
        ApplyCreditWizard = get_model("ApplyCreditWizard")
        wizard = await ApplyCreditWizard.new(
            {
                "target_document": target.id,
                "credit_document": credit.id,
                "amount": amount,
                "currency": self.usd.id,
            }
        )
        await wizard.action_confirm()

    async def _reload(self, document):
        FinancialDocument = get_model("FinancialDocument")
        reloaded = await FinancialDocument.filter(id=document.id).first()
        await reloaded.compute_payment_history()
        await reloaded.compute_outstanding_credits()
        return reloaded

    async def test_applied_credit_leaves_no_phantom_balance(self):
        invoice = await self._create_posted_invoice(total_line_amount=500.0, tax=False)
        credit = await self._posted_credit_note(200.0)

        await self._apply_credit(invoice, credit, 200.0)

        invoice = await self._reload(invoice)
        credit = await self._reload(credit)

        self.assertEqual(invoice.total_due, 300.0)
        self.assertEqual(invoice.payment_status, "Partially Paid")
        self.assertEqual(credit.total_due, 0.0)
        self.assertEqual(credit.payment_status, "Paid")

        # The application's own entry is fully matched, so it is not offered back to the
        # contact as spendable credit.
        self.assertEqual(
            invoice.outstanding_credits,
            [],
            "the credit application must not resurface as available credit",
        )

    async def test_history_row_opens_the_application_payment(self):
        invoice = await self._create_posted_invoice(total_line_amount=500.0, tax=False)
        credit = await self._posted_credit_note(200.0)

        await self._apply_credit(invoice, credit, 200.0)
        invoice = await self._reload(invoice)

        self.assertEqual(len(invoice.payment_history), 1)
        row = invoice.payment_history[0]
        self.assertEqual(row["model"], "Payment")
        self.assertEqual(row["amount"], 200.0)
        self.assertTrue(row["payment_id"])

        # The row carries the PAYMENT's own series number, not a value composed from the two
        # documents. That composition was removed deliberately: applying the same credit to the
        # same invoice twice — two partial applications — produced the identical string both
        # times (see `apply_credit_wizard.action_confirm`). Traceability lives on the memo,
        # which is where that reference moved, so that is what this asserts.
        self.assertTrue(row["number"], "the row must still identify a payment")
        payment = await get_model("Payment").filter(id=row["payment_id"]).first()
        self.assertIn(
            credit.number, payment.memo or "",
            "the application payment must name the credit note it applied",
        )

        # Drive the row action the way the widget does.
        action = await invoice.action_view_allocation(item_id=row["id"], item=row)
        self.assertEqual(action["model"], "Payment")
        self.assertEqual(action["record_id"], row["payment_id"])

    async def test_credit_note_history_points_back_at_the_invoice(self):
        invoice = await self._create_posted_invoice(total_line_amount=500.0, tax=False)
        credit = await self._posted_credit_note(200.0)

        await self._apply_credit(invoice, credit, 200.0)
        credit = await self._reload(credit)

        self.assertEqual(len(credit.payment_history), 1)
        row = credit.payment_history[0]
        # The credit note was consumed by the same application payment.
        self.assertEqual(row["model"], "Payment")
        action = await credit.action_view_allocation(item_id=row["id"], item=row)
        self.assertEqual(action["model"], "Payment")

    async def test_history_row_opens_a_hand_matched_journal_entry(self):
        """A match made outside the payment flow still opens the record behind it."""
        invoice = await self._create_posted_invoice(total_line_amount=500.0, tax=False)

        JournalEntry = get_model("JournalEntry")
        JEL = get_model("JournalEntryLine")
        Reconciliation = get_model("Reconciliation")

        await self.company.fetch_related("currency")
        entry = await JournalEntry.create(
            number="MISC-MATCH-001",
            date=date.today(),
            journal=self.sale_journal.id,
            company=self.company.id,
            state="Draft",
            currency=self.usd.id,
            company_currency=self.usd.id,
        )
        await JEL.create(
            [
                {
                    "entry": entry.id,
                    "account": self.receivable_account.id,
                    "debit": 0.0,
                    "credit": 100.0,
                    "label": "Write-off",
                    "contact": self.customer.id,
                },
                {
                    "entry": entry.id,
                    "account": self.income_account.id,
                    "debit": 100.0,
                    "credit": 0.0,
                    "label": "Write-off",
                },
            ]
        )
        await entry.post()

        await invoice.fetch_related("entry", "entry__lines", "entry__lines__account")
        invoice_recv = next(
            l for l in invoice.entry.lines if l.account and l.account.type == "Receivable"
        )
        await entry.fetch_related("lines", "lines__account")
        misc_recv = next(l for l in entry.lines if l.account and l.account.type == "Receivable")

        await Reconciliation.create(
            debit_line=invoice_recv.id,
            credit_line=misc_recv.id,
            amount=100.0,
            currency=self.usd.id,
            exchange_rate=1.0,
            date=date.today(),
        )

        invoice = await self._reload(invoice)
        self.assertEqual(len(invoice.payment_history), 1)
        row = invoice.payment_history[0]
        self.assertEqual(row["model"], "JournalEntry")
        self.assertEqual(row["number"], "MISC-MATCH-001")

        # A navigable payload the Shell acts on — not a bare descriptor, which the client
        # has no case for and answers with a blank success toast.
        action = await invoice.action_view_allocation(item_id=row["id"], item=row)
        self.assertEqual(action["type"], "window_action")
        self.assertEqual(action["identifier"], "journal_entry_action")
        self.assertEqual(action["model"], "JournalEntry")
        self.assertEqual(action["record_id"], entry.id)

    async def test_directly_matched_document_row_opens_that_document(self):
        """The shape left by credit applications made before the fix still opens."""
        invoice = await self._create_posted_invoice(total_line_amount=500.0, tax=False)
        credit = await self._posted_credit_note(200.0)

        Reconciliation = get_model("Reconciliation")
        await invoice.fetch_related("entry", "entry__lines", "entry__lines__account")
        await credit.fetch_related("entry", "entry__lines", "entry__lines__account")
        invoice_recv = next(l for l in invoice.entry.lines if l.account and l.account.type == "Receivable")
        credit_recv = next(l for l in credit.entry.lines if l.account and l.account.type == "Receivable")

        await Reconciliation.create(
            debit_line=invoice_recv.id,
            credit_line=credit_recv.id,
            amount=200.0,
            currency=self.usd.id,
            exchange_rate=1.0,
            date=date.today(),
        )

        invoice = await self._reload(invoice)
        row = invoice.payment_history[0]
        self.assertEqual(row["model"], "FinancialDocument")
        self.assertEqual(row["number"], credit.number)

        action = await invoice.action_view_allocation(item_id=row["id"], item=row)
        self.assertEqual(action["type"], "window_action")
        self.assertEqual(action["identifier"], "financial_document_credit_note_action")
        self.assertEqual(action["record_id"], credit.id)

    async def test_unreconciling_returns_the_credit_to_the_contact(self):
        """Undoing the match reopens the invoice and leaves the credit re-appliable."""
        invoice = await self._create_posted_invoice(total_line_amount=500.0, tax=False)
        credit = await self._posted_credit_note(200.0)

        await self._apply_credit(invoice, credit, 200.0)
        invoice = await self._reload(invoice)
        row = invoice.payment_history[0]

        await invoice.action_unreconcile(item_id=row["id"])

        invoice = await self._reload(invoice)
        credit = await self._reload(credit)

        self.assertEqual(invoice.total_due, 500.0)
        self.assertEqual(invoice.payment_status, "Unpaid")
        self.assertEqual(invoice.payment_history, [])

        # The credit note stays spent — it now sits in the application payment, which is
        # offered back as credit for exactly the amount released, not double.
        self.assertEqual(credit.total_due, 0.0)
        available = [c for c in invoice.outstanding_credits if c["record_type"] == "Payment"]
        self.assertEqual(len(available), 1)
        self.assertEqual(available[0]["available"], 200.0)

    async def test_row_without_metadata_is_traced(self):
        """A row rendered before the metadata existed still resolves to its record."""
        invoice = await self._create_posted_invoice(total_line_amount=500.0, tax=False)
        credit = await self._posted_credit_note(200.0)

        await self._apply_credit(invoice, credit, 200.0)
        invoice = await self._reload(invoice)
        row = invoice.payment_history[0]

        action = await invoice.action_view_allocation(item_id=row["id"], item={"payment_id": None})
        self.assertEqual(action["model"], "Payment")
        self.assertEqual(action["record_id"], row["payment_id"])
