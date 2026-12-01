# SPDX-License-Identifier: Apache-2.0
"""Settlements that read Paid must actually clear the books.

Each test pins a way a settlement used to report success while the ledger disagreed:

* a refund to a customer booked to Payable "paid" the customer's credit note, leaving
  Receivable and Payable each open by the full amount;
* a reconciliation could pair lines on two different accounts, or two debits;
* the outstanding-credits list offered payments that could never settle the document;
* cancelling a payment left the exchange difference its settlement booked still posted,
  so the invoice reopened short;
* applying a foreign credit note valued both documents at the document-currency figure
  posted as company currency, leaving both part-open and the realized loss unbooked;
* a write-off of a foreign invoice cleared its company value but left the written-off
  foreign amount open on the receivable, for every revaluation to mark to market.
"""

from datetime import date, timedelta
import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, Q, UserError, ValidationError


class SettlementBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        Currency = get_model("Currency")
        Company = get_model("Company")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        Contact = get_model("Contact")
        CurrencyRate = get_model("CurrencyRate")
        Mapping = get_model("AccountRoleMapping")

        cls.usd = await Currency.filter(name="USD").first()
        cls.eur = await Currency.filter(name="EUR").include_archived().first()
        cls.company = await Company.create(name="Settlement Integrity Co", currency=cls.usd.id)
        await CurrencyRate.create(currency=cls.eur.id, company=cls.company.id, date=date.today(), rate=1.10)

        sfx = uuid.uuid4().hex[:6]
        cls.receivable = await Account.create(name="AR-SI", code=f"1200-SI-{sfx}", type="Receivable", reconcile=True)
        cls.payable = await Account.create(name="AP-SI", code=f"2100-SI-{sfx}", type="Payable", reconcile=True)
        cls.income = await Account.create(name="Income-SI", code=f"4000-SI-{sfx}", type="Income")
        cls.expense = await Account.create(name="Expense-SI", code=f"5000-SI-{sfx}", type="Expense")
        cls.bank = await Account.create(name="Bank-SI", code=f"1000-SI-{sfx}", type="Bank and Cash")
        cls.gain = await Account.create(name="FX Gain-SI", code=f"7000-SI-{sfx}", type="Other Income")
        cls.loss = await Account.create(name="FX Loss-SI", code=f"7100-SI-{sfx}", type="Expense")
        cls.write_off = await Account.create(name="Write-off-SI", code=f"6600-SI-{sfx}", type="Expense")
        # What every real company has: its Key Accounts point at the receivable/payable its
        # sale and purchase journals post to.
        for role, account in (
            ("accounts_receivable", cls.receivable),
            ("accounts_payable", cls.payable),
            ("currency_exchange_gain", cls.gain),
            ("currency_exchange_loss", cls.loss),
            ("write_off", cls.write_off),
        ):
            await Mapping.set_account(role, account.id, cls.company.id)

        def seq(tag):
            return Sequence.create(identifier=f"si_{tag}_{sfx}", prefix=f"SI-{tag}-{sfx}-", size=4, next_number=1)

        sale_seq, rev_seq, pur_seq, bank_seq, misc_seq = (
            await seq("inv"), await seq("rev"), await seq("bill"), await seq("bnk"), await seq("misc")
        )
        cls.sale_journal = await Journal.create(
            name="Sale-SI", type="Sale", default_account=cls.receivable.id, company=cls.company.id,
            currency=cls.usd.id, numbering_sequence=sale_seq.id, reversal_numbering_sequence=rev_seq.id,
        )
        cls.purchase_journal = await Journal.create(
            name="Purchase-SI", type="Purchase", default_account=cls.payable.id, company=cls.company.id,
            currency=cls.usd.id, numbering_sequence=pur_seq.id, reversal_numbering_sequence=rev_seq.id,
        )
        cls.bank_journal = await Journal.create(
            name="Bank-SI", type="Bank", default_account=cls.bank.id, company=cls.company.id,
            currency=cls.usd.id, numbering_sequence=bank_seq.id,
        )
        await Journal.create(
            name="Misc-SI", type="Miscellaneous", default_account=cls.bank.id, company=cls.company.id,
            currency=cls.usd.id, numbering_sequence=misc_seq.id,
        )
        cls.customer = await Contact.create(name="SI Customer", is_customer=True)
        cls.vendor = await Contact.create(name="SI Vendor", is_vendor=True)

    @classmethod
    async def _document(cls, doc_type, amount, currency=None, rate=None, contact=None):
        FinancialDocument = get_model("FinancialDocument")
        sale = doc_type in ("Customer Invoice", "Credit Note")
        vals = dict(
            type=doc_type,
            contact=(contact or (cls.customer if sale else cls.vendor)).id,
            journal=(cls.sale_journal if sale else cls.purchase_journal).id,
            company=cls.company.id,
            currency=(currency or cls.usd).id,
            date=date.today(),
            due_date=date.today() + timedelta(days=30),
        )
        if rate is not None:
            vals["exchange_rate"] = rate
        doc = await FinancialDocument.create(**vals)
        await doc.update(lines=[["create", {
            "description": "Item", "quantity": 1.0, "unit_price": amount,
            "account": (cls.income if sale else cls.expense).id,
        }]])
        await doc.post()
        return await FinancialDocument.filter(id=doc.id).first()

    @classmethod
    async def _payment(cls, payment_type, amount, contact, partner_type=None, currency=None, on=None):
        Payment = get_model("Payment")
        vals = dict(
            type=payment_type, date=on or date.today(), contact=contact.id, journal=cls.bank_journal.id,
            company=cls.company.id, total_amount=amount, currency=(currency or cls.usd).id,
        )
        if partner_type:
            vals["partner_type"] = partner_type
        payment = await Payment.create(**vals)
        await payment.post()
        return await Payment.filter(id=payment.id).first()

    async def _control_lines(self, record):
        await record.fetch_related("entry", "entry__lines", "entry__lines__account")
        return [l for l in record.entry.lines if l.account and l.account.type in ("Receivable", "Payable")]

    async def _reload(self, doc):
        return await get_model("FinancialDocument").filter(id=doc.id).first()


class TestPartnerDecidesTheControlAccount(SettlementBase):
    async def test_refund_to_customer_settles_the_credit_note_on_receivable(self):
        """Scenario A: credit note 200 + a 200 refund sent to the customer."""
        JournalEntryLine = get_model("JournalEntryLine")
        credit_note = await self._document("Credit Note", 200.0)
        refund = await self._payment("Send", 200.0, self.customer, partner_type="Customer")

        refund_control = await self._control_lines(refund)
        self.assertEqual([l.account_id for l in refund_control], [self.receivable.id])
        self.assertAlmostEqual(refund_control[0].debit, 200.0, places=2)

        await refund.apply_to_document(credit_note)

        credit_note = await self._reload(credit_note)
        self.assertEqual(credit_note.payment_status, "Paid")
        for line in await self._control_lines(credit_note) + await self._control_lines(refund):
            line = await JournalEntryLine.filter(id=line.id).first()
            self.assertAlmostEqual(line.amount_residual, 0.0, places=2)
        # Nothing was ever put on Payable.
        on_payable = await JournalEntryLine.filter(
            account=self.payable.id, contact=self.customer.id, entry__state="Posted"
        ).count()
        self.assertEqual(on_payable, 0)

    async def test_a_payable_refund_cannot_settle_a_receivable_credit_note(self):
        """The old wrong answer: a Send defaulting to Vendor lands on Payable and must not
        be able to mark a Receivable credit note Paid."""
        credit_note = await self._document("Credit Note", 200.0)
        refund = await self._payment("Send", 200.0, self.customer)
        self.assertEqual(refund.partner_type, "Vendor")
        with self.assertRaises(UserError):
            await refund.apply_to_document(credit_note)
        credit_note = await self._reload(credit_note)
        self.assertEqual(credit_note.payment_status, "Unpaid")

    async def test_wizard_payment_of_a_bill_is_a_vendor_send(self):
        """The payment wizard used to create every payment as a Receive."""
        bill = await self._document("Vendor Bill", 80.0)
        wizard = await get_model("RecordPaymentWizard").new({
            "financial_document": bill.id, "amount": 80.0, "date": date.today(),
            "journal": self.bank_journal.id, "currency": self.usd.id, "invoice_number": bill.number,
            "amount_due": 80.0, "invoice_total": 80.0,
        })
        await wizard.action_confirm()
        payment = await get_model("Payment").filter(financial_document=bill.id).first()
        self.assertEqual((payment.type, payment.partner_type), ("Send", "Vendor"))
        self.assertEqual((await self._reload(bill)).payment_status, "Paid")


class TestReconciliationRefusesNonSettlements(SettlementBase):
    async def test_lines_on_different_accounts_are_refused(self):
        """Scenario B: an invoice (Receivable) and a bill (Payable) for one contact."""
        invoice = await self._document("Customer Invoice", 100.0, contact=self.vendor)
        bill = await self._document("Vendor Bill", 100.0)
        (ar_line,) = await self._control_lines(invoice)
        (ap_line,) = await self._control_lines(bill)
        with self.assertRaises(ValidationError):
            await get_model("Reconciliation").create(
                debit_line=ar_line.id, credit_line=ap_line.id, amount=100.0, currency=self.usd.id
            )

    async def test_two_debits_are_refused(self):
        first = await self._document("Customer Invoice", 100.0)
        second = await self._document("Customer Invoice", 100.0)
        (a,) = await self._control_lines(first)
        (b,) = await self._control_lines(second)
        with self.assertRaises(ValidationError):
            await get_model("Reconciliation").create(
                debit_line=a.id, credit_line=b.id, amount=100.0, currency=self.usd.id
            )


class TestOutstandingCreditsOfferOnlyWhatSettles(SettlementBase):
    async def test_credit_note_is_offered_customer_refunds_not_customer_receipts(self):
        credit_note = await self._document("Credit Note", 50.0)
        refund = await self._payment("Send", 50.0, self.customer, partner_type="Customer")
        receipt = await self._payment("Receive", 50.0, self.customer)
        vendor_send = await self._payment("Send", 50.0, self.customer)  # Payable

        offered = {row["id"] for row in (await self._reload(credit_note)).outstanding_credits
                   if row["model"] == "Payment"}
        self.assertIn(refund.id, offered)
        self.assertNotIn(receipt.id, offered)
        self.assertNotIn(vendor_send.id, offered)

    async def test_debit_note_is_offered_vendor_refunds_not_customer_receipts(self):
        debit_note = await self._document("Debit Note", 40.0)
        vendor_refund = await self._payment("Receive", 40.0, self.vendor, partner_type="Vendor")
        customer_receipt = await self._payment("Receive", 40.0, self.vendor)  # Receivable

        offered = {row["id"] for row in (await self._reload(debit_note)).outstanding_credits
                   if row["model"] == "Payment"}
        self.assertIn(vendor_refund.id, offered)
        self.assertNotIn(customer_receipt.id, offered)

        await vendor_refund.apply_to_document(debit_note)
        self.assertEqual((await self._reload(debit_note)).payment_status, "Paid")


class TestForeignSettlementsClose(SettlementBase):
    async def test_cancelling_the_payment_reverses_its_exchange_difference(self):
        """100 EUR invoiced at 1.20 and paid today at 1.10: applying books a 10 loss whose
        control leg clears the invoice. Cancelling the payment must reopen the invoice at
        its full 100 — it used to stay at 91.67, the loss still posted against it."""
        invoice = await self._document("Customer Invoice", 100.0, currency=self.eur, rate=1.20)
        payment = await self._payment("Receive", 100.0, self.customer, currency=self.eur)
        await payment.apply_to_document(invoice)
        invoice = await self._reload(invoice)
        self.assertEqual(invoice.payment_status, "Paid")

        recons = await get_model("Reconciliation").filter(
            Q(exchange_entry__isnull=False) & Q(debit_line__entry=invoice.entry_id)
        ).all()
        fx_entry_ids = {r.exchange_entry_id for r in recons}
        self.assertEqual(len(fx_entry_ids), 1, "the settlement should own its exchange entry")

        await payment.cancel()

        invoice = await self._reload(invoice)
        self.assertAlmostEqual(invoice.total_due, 100.0, places=2)
        self.assertEqual(invoice.payment_status, "Unpaid")
        fx_entry = await get_model("JournalEntry").filter(id=next(iter(fx_entry_ids))).first()
        self.assertEqual(fx_entry.state, "Cancelled")

    async def test_applying_a_foreign_credit_note_values_each_side_at_its_own_rate(self):
        """EUR invoice 100 @1.20 + EUR credit note 100 @1.10: both close, a 10 loss."""
        JournalEntryLine = get_model("JournalEntryLine")
        invoice = await self._document("Customer Invoice", 100.0, currency=self.eur, rate=1.20)
        credit_note = await self._document("Credit Note", 100.0, currency=self.eur, rate=1.10)

        wizard = await get_model("ApplyCreditWizard").new({
            "target_document": invoice.id, "credit_document": credit_note.id, "amount": 100.0,
            "currency": self.eur.id, "target_number": invoice.number, "target_due": 100.0,
            "credit_number": credit_note.number, "credit_available": 100.0,
        })
        await wizard.action_confirm()

        invoice, credit_note = await self._reload(invoice), await self._reload(credit_note)
        self.assertEqual(invoice.payment_status, "Paid")
        self.assertEqual(credit_note.payment_status, "Paid")
        open_ar = await JournalEntryLine.filter(
            account=self.receivable.id, contact=self.customer.id, entry__state="Posted"
        ).sum("amount_residual")
        self.assertAlmostEqual(float(open_ar or 0.0), 0.0, places=2)
        loss = await JournalEntryLine.filter(account=self.loss.id, entry__state="Posted").sum("debit")
        self.assertAlmostEqual(float(loss or 0.0), 10.0, places=2)

    async def test_write_off_of_a_foreign_invoice_leaves_no_foreign_balance(self):
        """110 EUR invoice paid 100 EUR with the 10 written off: nothing foreign stays open."""
        JournalEntryLine = get_model("JournalEntryLine")
        invoice = await self._document("Customer Invoice", 110.0, currency=self.eur, rate=1.10)
        wizard = await get_model("RecordPaymentWizard").new({
            "financial_document": invoice.id, "amount": 100.0, "date": date.today(),
            "journal": self.bank_journal.id, "currency": self.eur.id, "exchange_rate": 1.10,
            "invoice_number": invoice.number, "amount_due": 110.0, "invoice_total": 110.0,
            "write_off_difference": True, "write_off_account": self.write_off.id,
        })
        await wizard.action_confirm()

        self.assertEqual((await self._reload(invoice)).payment_status, "Paid")
        foreign = await JournalEntryLine.filter(
            Q(account=self.receivable.id) & Q(currency=self.eur.id) & Q(entry__state="Posted")
        ).sum("amount_currency")
        self.assertAlmostEqual(float(foreign or 0.0), 0.0, places=2)

    async def test_write_off_clears_the_receivable_to_the_cent(self):
        """841.68 EUR booked at 1.081546 (910.32), paid 824.85 at 1.079982 with the 16.83 rest
        written off. Converted on their own the two legs took 892.11 + 18.20 = 910.31 off a
        910.32 receivable, leaving the invoice Partially Paid with 0.01 due."""
        invoice = await self._document("Customer Invoice", 841.68, currency=self.eur, rate=1.081546)
        wizard = await get_model("RecordPaymentWizard").new({
            "financial_document": invoice.id, "amount": 824.85, "date": date.today(),
            "journal": self.bank_journal.id, "currency": self.eur.id, "exchange_rate": 1.079982,
            "invoice_number": invoice.number, "amount_due": 841.68, "invoice_total": 841.68,
            "write_off_difference": True, "write_off_account": self.write_off.id,
        })
        await wizard.action_confirm()
        invoice = await self._reload(invoice)
        self.assertEqual(invoice.payment_status, "Paid")
        self.assertEqual(invoice.total_due, 0.0)
        residual = sum(abs(l.amount_residual) for l in await self._control_lines(invoice))
        self.assertAlmostEqual(residual, 0.0, places=6)


class TestReversalKeepsTheDocumentCurrency(SettlementBase):
    """A credit note made from a foreign-currency invoice is in the invoice's currency, at the
    rate on its own date. Cloning the invoice re-derived its editable computes after the lines
    were copied, so the currency fell back to the company's: a 500 EUR invoice was credited
    as 500 USD — the same figures, booked at par — and applying it left the books short."""

    async def test_credit_note_of_a_euro_invoice_is_in_euros_at_its_own_rate(self):
        # The invoice is from last week, at last week's rate on file (1.25); the credit note
        # is raised today.
        last_week = date.today() - timedelta(days=7)
        await get_model("CurrencyRate").create(currency=self.eur.id, company=self.company.id, date=last_week, rate=1.25)
        Doc = get_model("FinancialDocument")
        invoice = await self._dated_invoice(last_week)
        self.assertAlmostEqual(invoice.exchange_rate, 1.25, places=6)
        await invoice.action_create_reversal()
        note = await Doc.filter(source_document=invoice.number, type="Credit Note").order_by("id DESC").first()
        self.assertEqual(note.currency_id, self.eur.id)
        self.assertAlmostEqual(note.total_amount, 500.0, places=2)
        # Dated today, so today's rate (1.10), not the invoice's 1.25 and not parity.
        self.assertAlmostEqual(note.exchange_rate, 1.10, places=6)
        await note.post()
        note = await self._reload(note)
        control = await self._control_lines(note)
        self.assertAlmostEqual(sum(l.credit - l.debit for l in control), 550.0, places=2)

    async def _dated_invoice(self, on):
        Doc = get_model("FinancialDocument")
        doc = await Doc.create(
            type="Customer Invoice", contact=self.customer.id, journal=self.sale_journal.id,
            company=self.company.id, currency=self.eur.id, date=on, due_date=on + timedelta(days=30),
        )
        await doc.update(lines=[["create", {"description": "Item", "quantity": 1.0, "unit_price": 500.0,
                                            "account": self.income.id}]])
        await doc.post()
        return await Doc.filter(id=doc.id).first()
