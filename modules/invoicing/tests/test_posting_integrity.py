# SPDX-License-Identifier: Apache-2.0
"""What is posted stays what the books say — and leaves them only through a cancel.

Each of these shipped and raised nothing:
- cancelling a document left its journal entry Posted, so a cancelled invoice kept its revenue
  and receivable; resetting and re-posting it booked them twice;
- cancelling a paid invoice marked its payment Cancelled while the bank entry stayed posted;
- a posted entry's lines, and a posted invoice's lines, could be edited;
- an entry one cent out of balance could post;
- a foreign invoice's amount due came out a cent above its total straight after posting;
- an exchange rate of 0 posted at parity;
- payment terms with a fixed first instalment posted 0 for it.

Run: ./fullfinity-server -c config.yaml test --module invoicing -k test_posting_integrity
"""

from datetime import date, timedelta

from fullfinity.engine.base import get_model
from fullfinity.modules.invoicing.tests.test_invoicing_gaps import InvoicingGapsTestBase


class PostingIntegrityTest(InvoicingGapsTestBase):
    async def test_cancelling_takes_the_document_out_of_the_books(self):
        FD = get_model("FinancialDocument")
        invoice = await self._create_posted_invoice(amount=100.0)
        await invoice.cancel()
        entry = await get_model("JournalEntry").filter(id=invoice.entry_id).first()
        self.assertEqual(entry.state, "Cancelled")

        invoice = await FD.filter(id=invoice.id).first()
        await invoice.reset()
        invoice = await FD.filter(id=invoice.id).first()
        await invoice.post()
        posted = await get_model("JournalEntryLine").filter(
            entry__state="Posted", label=invoice.number, account__id=self.receivable_account.id
        ).all()
        self.assertEqual(len(posted), 1, "re-posting a cancelled invoice booked its receivable twice")

    async def test_a_payment_survives_its_invoice_being_cancelled(self):
        invoice = await self._create_posted_invoice(amount=100.0)
        await self._pay_invoice_full(invoice)
        payment = await get_model("Payment").filter(financial_document=invoice.id).first()
        await invoice.cancel()
        payment = await get_model("Payment").filter(id=payment.id).first()
        await payment.fetch_related("entry")
        self.assertEqual(payment.state, "Posted")
        self.assertEqual(payment.entry.state, "Posted")
        # Nothing is matched to it any more: it is open again, the customer's credit.
        lines = await get_model("JournalEntryLine").filter(entry__id=payment.entry_id).all()
        self.assertTrue(any(abs(line.amount_residual) > 0.005 for line in lines))

    async def test_posted_lines_are_frozen(self):
        invoice = await self._create_posted_invoice(amount=100.0)
        line = await get_model("JournalEntryLine").filter(entry__id=invoice.entry_id).first()
        doc_line = await get_model("FinancialDocumentLine").filter(financial_document=invoice.id).first()
        async with self.act_as_role("invoicing_admin"):
            type(self).env.active_company_ids = [self.company_a.id]
            with self.assertRaises(Exception):
                await line.update(credit=line.credit + 50.0, debit=line.debit)
            with self.assertRaises(Exception):
                await doc_line.update(unit_price=250.0)
        with self.assertRaises(Exception):
            await get_model("JournalEntryLine").create(
                entry=invoice.entry_id, account=self.income_account.id, debit=0.0, credit=1.0, label="Late"
            )
        with self.assertRaises(Exception):
            await get_model("FinancialDocumentLine").create(
                financial_document=invoice.id, description="Late", quantity=1.0, unit_price=1.0,
                account=self.income_account.id,
            )

    async def test_an_entry_a_cent_out_does_not_post(self):
        entry = (await get_model("JournalEntry").create(
            date=date.today(), journal=self.bank_journal.id, currency=self.usd.id, state="Draft",
        ))[0]
        Line = get_model("JournalEntryLine")
        await Line.create(entry=entry.id, account=self.bank_account.id, debit=0.03, credit=0.0, label="x")
        await Line.create(entry=entry.id, account=self.expense_account.id, debit=0.0, credit=0.02, label="x")
        with self.assertRaises(Exception):
            await entry.post()

    async def test_a_foreign_invoice_is_due_exactly_its_total(self):
        FD = get_model("FinancialDocument")
        invoice = (await FD.create(
            type="Customer Invoice", contact=self.customer.id, journal=self.sale_journal.id,
            company=self.company_a.id, currency=self.eur.id, date=date.today(), exchange_rate=1.10,
        ))[0]
        await invoice.update(lines=[["create", {
            "description": f"Part {i}", "quantity": 1.0, "unit_price": 10.05, "account": self.income_account.id,
        }] for i in range(3)])
        await invoice.post()
        invoice = await FD.filter(id=invoice.id).first()
        self.assertAlmostEqual(invoice.total_due, invoice.total_amount, places=2)
        self.assertEqual(invoice.payment_status, "Unpaid")

    async def test_rounding_drift_never_lands_on_the_tax(self):
        """Twenty 0.33 lines at 10% at a rate of 1.10: each line converts to 0.36 (7.20),
        the tax 0.60 to 0.66, but the total 7.20 converts to 7.92 — six cents of drift. The
        tax line is the largest counterpart, and the drift used to land on it, booking 0.72
        of VAT for 0.66 charged. Booked VAT is the tax converted on its own."""
        FD = get_model("FinancialDocument")
        invoice = (await FD.create(
            type="Customer Invoice", contact=self.customer.id, journal=self.sale_journal.id,
            company=self.company_a.id, currency=self.eur.id, date=date.today(), exchange_rate=1.10,
        ))[0]
        await invoice.update(lines=[["create", {
            "description": f"Pin {i}", "quantity": 1.0, "unit_price": 0.33, "account": self.income_account.id,
            "taxes": [["set", [self.tax_10.id]]],
        }] for i in range(20)])
        await invoice.post()
        invoice = await FD.filter(id=invoice.id).first()
        self.assertAlmostEqual(invoice.total_tax, 0.60, places=2)
        await invoice.fetch_related("entry", "entry__lines")
        tax_lines = [line for line in invoice.entry.lines if line.tax_id]
        self.assertEqual(len(tax_lines), 1)
        self.assertAlmostEqual(tax_lines[0].credit, 0.66, places=2)
        # The entry still balances and the receivable is the total converted once.
        lines = invoice.entry.lines
        self.assertAlmostEqual(sum(l.debit for l in lines), sum(l.credit for l in lines), places=2)
        self.assertAlmostEqual(sum(l.debit for l in lines), 7.92, places=2)

    async def test_a_foreign_invoice_needs_a_rate(self):
        FD = get_model("FinancialDocument")
        invoice = (await FD.create(
            type="Customer Invoice", contact=self.customer.id, journal=self.sale_journal.id,
            company=self.company_a.id, currency=self.eur.id, date=date.today(), exchange_rate=0.0,
        ))[0]
        await invoice.update(lines=[["create", {
            "description": "Item", "quantity": 1.0, "unit_price": 100.0, "account": self.income_account.id,
        }]])
        with self.assertRaises(Exception):
            await invoice.post()

    async def test_end_of_month_and_day_of_month_terms(self):
        """30 days end of month, the 10th of the following month, and a split of the two —
        each instalment falls due by its own line's rule, and a document's due date is the
        last of them. "Fixed" used to be offered here and then refused at posting."""
        Terms = get_model("PaymentTerm")
        Line = get_model("PaymentTermLine")

        eom = (await Terms.create(name="30 EOM"))[0]
        await Line.create(payment_term=eom.id, days=30, due_date_computation="Days After End of Month")
        self.assertEqual(await eom.schedule(100.0, date(2026, 1, 15), exchange_rate=1.0), [(date(2026, 3, 2), 100.0)])
        # December rolls into the next year.
        self.assertEqual(await eom.schedule(100.0, date(2026, 12, 3), exchange_rate=1.0), [(date(2027, 1, 30), 100.0)])

        tenth = (await Terms.create(name="10th next month"))[0]
        await Line.create(
            payment_term=tenth.id, due_date_computation="Day of Following Month", day_of_month=10,
        )
        self.assertEqual(await tenth.schedule(100.0, date(2026, 1, 31), exchange_rate=1.0), [(date(2026, 2, 10), 100.0)])
        self.assertEqual(await tenth.schedule(100.0, date(2026, 12, 1), exchange_rate=1.0), [(date(2027, 1, 10), 100.0)])

        last_day = (await Terms.create(name="31st next month"))[0]
        await Line.create(
            payment_term=last_day.id, due_date_computation="Day of Following Month", day_of_month=31,
        )
        # February has no 31st: its last day.
        self.assertEqual(await last_day.schedule(100.0, date(2026, 1, 20), exchange_rate=1.0), [(date(2026, 2, 28), 100.0)])

        split = (await Terms.create(name="Half on the 10th, half 30 EOM"))[0]
        await Line.create(
            payment_term=split.id, sequence=1, percentage=50.0,
            due_date_computation="Day of Following Month", day_of_month=10,
        )
        await Line.create(
            payment_term=split.id, sequence=2, days=30, due_date_computation="Days After End of Month",
        )
        self.assertEqual(
            await split.schedule(1000.0, date(2026, 1, 15), exchange_rate=1.0),
            [(date(2026, 2, 10), 500.0), (date(2026, 3, 2), 500.0)],
        )
        self.assertEqual(await split.final_due_date(date(2026, 1, 15)), date(2026, 3, 2))

        # A day of the month is required for that rule, and must be a real day.
        with self.assertRaises(Exception):
            await Line.create(payment_term=tenth.id, due_date_computation="Day of Following Month")
        with self.assertRaises(Exception):
            await Line.create(
                payment_term=tenth.id, due_date_computation="Day of Following Month", day_of_month=32,
            )

        # Posted: the receivable falls due on the terms' date.
        invoice = (await get_model("FinancialDocument").create(
            type="Customer Invoice", contact=self.customer.id, journal=self.sale_journal.id,
            company=self.company_a.id, currency=self.usd.id, date=date(2026, 1, 15),
            payment_terms=split.id,
        ))[0]
        await invoice.update(lines=[["create", {
            "description": "Item", "quantity": 1.0, "unit_price": 1000.0, "account": self.income_account.id,
        }]])
        await invoice.post()
        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        self.assertEqual(invoice.due_date, date(2026, 3, 2))
        receivable = await get_model("JournalEntryLine").filter(
            entry__id=invoice.entry_id, account__type="Receivable",
        ).all()
        self.assertEqual(
            sorted((line.due_date, line.debit) for line in receivable),
            [(date(2026, 2, 10), 500.0), (date(2026, 3, 2), 500.0)],
        )

    async def test_a_fixed_first_instalment_is_collected(self):
        terms = (await get_model("PaymentTerm").create(name="100 now, rest in 30"))[0]
        Line = get_model("PaymentTermLine")
        await Line.create(payment_term=terms.id, sequence=1, fixed_amount=100.0, days=0)
        await Line.create(payment_term=terms.id, sequence=2, days=30)
        schedule = await terms.schedule(1000.0, date(2026, 1, 1), exchange_rate=1.0)
        self.assertEqual(schedule, [(date(2026, 1, 1), 100.0), (date(2026, 1, 31), 900.0)])

    async def test_a_fixed_instalment_is_converted_into_the_documents_currency(self):
        """The fixed amount is in the company's currency; the schedule is in the document's.
        "100 now" on a document whose unit is worth 2 of the company's is 50 of its own now —
        it used to collect 100 of the document's currency, twice the amount."""
        terms = (await get_model("PaymentTerm").create(name="100 now, rest in 30 (fx)"))[0]
        Line = get_model("PaymentTermLine")
        await Line.create(payment_term=terms.id, sequence=1, fixed_amount=100.0, days=0)
        await Line.create(payment_term=terms.id, sequence=2, days=30)
        schedule = await terms.schedule(1000.0, date(2026, 1, 1), exchange_rate=2.0)
        self.assertEqual(schedule, [(date(2026, 1, 1), 50.0), (date(2026, 1, 31), 950.0)])
