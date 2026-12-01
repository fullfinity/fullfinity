# SPDX-License-Identifier: Apache-2.0
"""Three kinds of thing, three kinds of series — and no borrowing between them.

A document numbers from its document series (INV-, CN-, BILL-, DN-), a payment from the
payment series (PAY-), and a journal entry from its own journal's series (SJE-, PJE-,
BJE-, CJE-, MJE-). Nothing copies a number into another table, so every series lives in
exactly one place and "which numbers has this series spent?" has one answer.

It did not always. An invoice's number was stamped onto its ledger entry, which has its
own unique constraint on (company, number) — so one number lived in two tables, each
policed separately. A register's shift close, posted into the sales journal, then took
INV-00007 from the entries; the next invoice looked at the documents, saw INV-00006 as
the highest, took INV-00007 as well and died on that constraint. A derived series has no
counter to nudge past a clash, so every retry recomputed the same number and the
subscription cron that posts renewals failed on every run from then on.

Run: ./fullfinity-server -c config.yaml test --module invoicing -k numbering_run_shared
"""

import uuid
from datetime import date, timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class SeriesBoundaryTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        Account = get_model("Account")
        Company = get_model("Company")
        Contact = get_model("Contact")
        Currency = get_model("Currency")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")

        cls.usd = await Currency.filter(name="USD").first()
        if not cls.usd:
            raise AssertionError("USD currency not found.")

        unique = str(uuid.uuid4())[:8]
        cls.company = await Company.create(name=f"Run Co {unique}", currency=cls.usd.id)

        cls.receivable = await Account.create(
            name=f"AR - Run {unique}", code=f"1200-{unique}", type="Receivable", reconcile=True
        )
        cls.income = await Account.create(
            name=f"Revenue - Run {unique}", code=f"4000-{unique}", type="Income"
        )
        cls.bank = await Account.create(
            name=f"Bank - Run {unique}", code=f"1100-{unique}", type="Bank and Cash"
        )
        cls.outstanding_receipts = await Account.create(
            name=f"Outstanding Receipts - Run {unique}", code=f"1201-{unique}",
            type="Receivable", reconcile=True,
        )
        cls.outstanding_payments = await Account.create(
            name=f"Outstanding Payments - Run {unique}", code=f"2101-{unique}",
            type="Payable", reconcile=True,
        )

        # The prefix carries the per-run token: a series starts at 1 whatever it is
        # called, and the constraint that matters is on (company, number).
        cls.doc_prefix = f"RUN-INV-{unique}-"
        cls.doc_seq = await Sequence.create(
            identifier=f"run_inv_{unique}", prefix=cls.doc_prefix, size=4, next_number=1
        )
        cls.bank_prefix = f"RUN-BNK-{unique}-"
        cls.bank_seq = await Sequence.create(
            identifier=f"run_bnk_{unique}", prefix=cls.bank_prefix, size=4, next_number=1
        )

        cls.sale_journal = await Journal.create(
            name=f"Sale - Run {unique}",
            type="Sale",
            default_account=cls.receivable.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=cls.doc_seq.id,
        )
        cls.bank_journal = await Journal.create(
            name=f"Bank - Run {unique}",
            type="Bank",
            default_account=cls.bank.id,
            payment_debit_account=cls.outstanding_receipts.id,
            payment_credit_account=cls.outstanding_payments.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=cls.bank_seq.id,
        )

        cls.customer = await Contact.create(name=f"Run Customer {unique}", is_customer=True)

    def counter_of(self, value):
        return int(value.rsplit("-", 1)[-1])

    async def _post_invoice(self, amount=100.0):
        FinancialDocument = get_model("FinancialDocument")
        invoice = await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.customer.id,
            journal=self.sale_journal.id,
            company=self.company.id,
            currency=self.usd.id,
            date=date.today(),
            due_date=date.today() + timedelta(days=30),
        )
        await invoice.update(lines=[["create", {
            "description": "Run test",
            "quantity": 1.0,
            "unit_price": amount,
            "account": self.income.id,
        }]])
        await invoice.post()
        return await FinancialDocument.filter(id=invoice.id).prefetch_related("entry").first()

    async def _post_entry(self, journal, amount=50.0, number=None):
        """A standalone ledger entry — a register close, a manual posting."""
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        vals = {
            "date": date.today(),
            "journal": journal.id,
            "currency": self.usd.id,
            "state": "Draft",
            "reference": "standalone",
        }
        if number:
            vals["number"] = number
        entry = await JournalEntry.create(**vals)
        await JournalEntryLine.create([
            {"entry": entry.id, "account": self.receivable.id, "debit": amount, "credit": 0.0,
             "label": "standalone"},
            {"entry": entry.id, "account": self.income.id, "debit": 0.0, "credit": amount,
             "label": "standalone"},
        ])
        entry = await JournalEntry.filter(id=entry.id).first()
        await entry.post()
        return await JournalEntry.filter(id=entry.id).first()


class EntrySeriesTest(SeriesBoundaryTestBase):
    """An entry numbers from its journal's series — never from the document series."""

    async def test_a_standalone_entry_in_a_sale_journal_does_not_take_an_invoice_number(self):
        """The shipped failure: a register's shift close, posted to the sales journal."""
        entry = await self._post_entry(self.sale_journal)

        self.assertFalse(
            entry.number.startswith(self.doc_prefix),
            f"an entry spent a number from the invoice series ({entry.number}) — the "
            f"invoice run now has a hole in it, and gapless is the legal requirement",
        )
        self.assertTrue(
            entry.number.startswith("SJE-"),
            f"a sale journal's entries number from the journal-entry series, got {entry.number}",
        )

    async def test_an_invoice_is_unaffected_by_an_entry_in_its_journal(self):
        await self._post_entry(self.sale_journal)
        first = await self._post_invoice()
        await self._post_entry(self.sale_journal)
        second = await self._post_invoice()

        self.assertTrue(first.number.startswith(self.doc_prefix))
        self.assertEqual(
            self.counter_of(second.number), self.counter_of(first.number) + 1,
            "an entry posted between two invoices consumed an invoice number",
        )

    async def test_an_invoices_entry_carries_its_own_number_and_names_the_invoice(self):
        invoice = await self._post_invoice()
        entry = invoice.entry

        self.assertIsNotNone(entry, "posting did not link the document to its entry")
        self.assertNotEqual(
            entry.number, invoice.number,
            "the entry was stamped with the document's number — one number in two tables, "
            "each with its own unique constraint on it",
        )
        self.assertEqual(
            entry.reference, invoice.number,
            "the entry does not name the document that raised it",
        )

    async def test_a_bank_journal_keeps_numbering_its_own_entries(self):
        """Only Sale and Purchase journals are redirected — their series is a document one."""
        entry = await self._post_entry(self.bank_journal)
        self.assertTrue(
            entry.number.startswith(self.bank_prefix),
            f"a bank journal's own series should number its entries, got {entry.number}",
        )


class PaymentSeriesTest(SeriesBoundaryTestBase):
    """A payment numbers from the payment series, not from its journal's."""

    async def test_a_payment_does_not_take_a_number_from_its_journals_series(self):
        Payment = get_model("Payment")
        payment = await Payment.create(
            type="Receive",
            date=date.today(),
            contact=self.customer.id,
            journal=self.bank_journal.id,
            company=self.company.id,
            total_amount=25.0,
            currency=self.usd.id,
        )
        await payment.post()
        payment = await Payment.filter(id=payment.id).prefetch_related("entry").first()

        self.assertTrue(
            payment.number.startswith("PAY-"),
            f"a payment numbers from the payment series, got {payment.number}",
        )
        self.assertTrue(
            payment.entry.number.startswith(self.bank_prefix),
            f"the payment's entry numbers from its journal, got {payment.entry.number}",
        )

    async def test_a_payment_and_an_entry_in_one_journal_cannot_collide(self):
        """Both used to derive '…-0001' — the second one written violated the constraint."""
        Payment = get_model("Payment")
        entry = await self._post_entry(self.bank_journal)
        payment = await Payment.create(
            type="Receive",
            date=date.today(),
            contact=self.customer.id,
            journal=self.bank_journal.id,
            company=self.company.id,
            total_amount=25.0,
            currency=self.usd.id,
        )
        await payment.post()
        payment = await Payment.filter(id=payment.id).prefetch_related("entry").first()

        self.assertNotEqual(payment.entry.number, entry.number)
        self.assertEqual(
            self.counter_of(payment.entry.number), self.counter_of(entry.number) + 1,
            "the payment's entry did not continue its journal's run",
        )


class HistoricalNumbersTest(SeriesBoundaryTestBase):
    """Numbers copied into the entries table BEFORE the rule above still bind.

    Nothing writes a document number into another table any more, but the rows that were
    written that way are still there, still under the entries table's unique constraint —
    and so is anything an import or an API client writes by hand. Derivation therefore
    reads every table a series lives in, not just the caller's own. Without that, an
    invoice re-issues a number the ledger already holds and the posting cannot succeed,
    on that database, ever.
    """

    async def test_an_invoice_skips_a_number_an_old_entry_still_holds(self):
        held = f"{self.doc_prefix}0001"
        await self._post_entry(self.sale_journal, number=held)

        invoice = await self._post_invoice()

        self.assertNotEqual(
            invoice.number, held,
            "an invoice re-issued a number the entries table already holds — posting it "
            "can only fail on journalentry_company_number_uniq",
        )
        self.assertEqual(self.counter_of(invoice.number), 2)
