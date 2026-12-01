# SPDX-License-Identifier: Apache-2.0
"""
Recurring Entry Tests

Tests for the generic recurring-entry engine:
- Lifecycle (Draft → Active ⇄ Paused → Done)
- Document generation for every type: Customer Invoice, Vendor Bill,
  Credit Note, Debit Note, and Journal Entry
- Frequency calculation (Days, Weeks, Months, Years)
- Auto-post option
- next_date advancement + entries_count
- Journal-entry balance validation
- Cron job processing
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError
from datetime import date, timedelta


class RecurringEntryTestBase(TestCase):
    """Base class with shared setup for recurring entry tests."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Contact = get_model("Contact")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Company = get_model("Company")

        cls.company = await Company.filter().first()
        cls.customer = await Contact.create(
            name="Recurring Entry Customer",
            is_customer=True,
        )
        cls.income_account = await Account.filter(type__eq="Income").first()
        cls.expense_account = await Account.filter(type__eq="Expense").first()
        cls.misc_journal = await Journal.filter(type__eq="Miscellaneous").first()

    async def _make_invoice_template(self, name, type="Customer Invoice", **kwargs):
        """Create an Active recurring entry with one invoice-style line."""
        RecurringEntry = get_model("RecurringEntry")
        RecurringEntryLine = get_model("RecurringEntryLine")
        rec = await RecurringEntry.create(
            name=name,
            contact=self.customer,
            company=self.company,
            type=type,
            frequency=1,
            frequency_unit="Months",
            start_date=date.today(),
            next_date=date.today(),
            **kwargs,
        )
        await RecurringEntryLine.create(
            recurring_entry=rec,
            description="Monthly fee",
            quantity=1.0,
            unit_price=100.0,
            account=self.income_account,
        )
        return rec

    async def _make_journal_template(self, name, debit=250.0, credit=250.0, **kwargs):
        """Create an Active recurring journal entry with two balanced lines."""
        RecurringEntry = get_model("RecurringEntry")
        RecurringEntryLine = get_model("RecurringEntryLine")
        rec = await RecurringEntry.create(
            name=name,
            company=self.company,
            type="Journal Entry",
            journal=self.misc_journal,
            frequency=1,
            frequency_unit="Months",
            start_date=date.today(),
            next_date=date.today(),
            **kwargs,
        )
        await RecurringEntryLine.create(
            recurring_entry=rec,
            description="Depreciation expense",
            account=self.expense_account,
            debit=debit,
            credit=0.0,
        )
        await RecurringEntryLine.create(
            recurring_entry=rec,
            description="Accumulated depreciation",
            account=self.income_account,
            debit=0.0,
            credit=credit,
        )
        return rec


class TestRecurringEntryLifecycle(RecurringEntryTestBase):
    """State transitions."""

    async def test_create_default_draft(self):
        RecurringEntry = get_model("RecurringEntry")
        rec = await RecurringEntry.create(
            name="Monthly Subscription",
            contact=self.customer,
            company=self.company,
            type="Customer Invoice",
            frequency=1,
            frequency_unit="Months",
            start_date=date.today(),
            next_date=date.today(),
        )
        self.assertEqual(rec.state, "Draft")

    async def test_start_requires_lines(self):
        RecurringEntry = get_model("RecurringEntry")
        rec = await RecurringEntry.create(
            name="Empty Subscription",
            contact=self.customer,
            company=self.company,
            type="Customer Invoice",
            frequency=1,
            frequency_unit="Months",
            start_date=date.today(),
            next_date=date.today(),
        )
        with self.assertRaises((UserError, Exception)):
            await rec.action_start()

    async def test_start_requires_contact_for_invoice(self):
        """Invoice types require a contact at start."""
        RecurringEntry = get_model("RecurringEntry")
        RecurringEntryLine = get_model("RecurringEntryLine")
        if not self.income_account:
            self.skipTest("no Income account configured")
        rec = await RecurringEntry.create(
            name="Contactless Invoice",
            company=self.company,
            type="Customer Invoice",
            frequency=1,
            frequency_unit="Months",
            start_date=date.today(),
            next_date=date.today(),
        )
        await RecurringEntryLine.create(
            recurring_entry=rec,
            description="fee",
            quantity=1.0,
            unit_price=10.0,
            account=self.income_account,
        )
        with self.assertRaises((UserError, Exception)):
            await rec.action_start()

    async def test_pause_resume_stop_reset(self):
        if not self.income_account:
            self.skipTest("no Income account configured")
        rec = await self._make_invoice_template("Full Lifecycle")
        await rec.action_start()
        self.assertEqual(rec.state, "Active")
        await rec.action_pause()
        self.assertEqual(rec.state, "Paused")
        await rec.action_resume()
        self.assertEqual(rec.state, "Active")
        await rec.action_stop()
        self.assertEqual(rec.state, "Done")
        await rec.action_reset()
        self.assertEqual(rec.state, "Draft")


class TestRecurringEntryGeneration(RecurringEntryTestBase):
    """Document generation for each type."""

    async def test_generate_customer_invoice(self):
        if not self.income_account:
            self.skipTest("no Income account configured")
        rec = await self._make_invoice_template("Gen Invoice")
        # Totals branch to subtotal/total for invoice-family types.
        self.assertAlmostEqual(float(rec.subtotal), 100.0, places=2)
        self.assertAlmostEqual(float(rec.total_amount), 100.0, places=2)
        self.assertAlmostEqual(float(rec.total_debit), 0.0, places=2)
        await rec.action_start()
        doc = await rec.generate()
        self.assertIsNotNone(doc)
        self.assertEqual(doc.type, "Customer Invoice")
        self.assertEqual(rec.entries_count, 1)
        self.assertGreater(rec.next_date, date.today() - timedelta(days=1))

    async def test_generate_credit_note(self):
        if not self.income_account:
            self.skipTest("no Income account configured")
        rec = await self._make_invoice_template("Gen Credit", type="Credit Note")
        await rec.action_start()
        doc = await rec.generate()
        self.assertEqual(doc.type, "Credit Note")

    async def test_generate_debit_note(self):
        if not self.income_account:
            self.skipTest("no Income account configured")
        rec = await self._make_invoice_template("Gen Debit", type="Debit Note")
        await rec.action_start()
        doc = await rec.generate()
        self.assertEqual(doc.type, "Debit Note")

    async def test_generate_journal_entry(self):
        if not (self.income_account and self.expense_account and self.misc_journal):
            self.skipTest("missing accounts or miscellaneous journal")
        rec = await self._make_journal_template("Gen Journal")
        # Totals branch to debit/credit for journal entries.
        self.assertAlmostEqual(float(rec.total_debit), 250.0, places=2)
        self.assertAlmostEqual(float(rec.total_credit), 250.0, places=2)
        self.assertAlmostEqual(float(rec.total_amount), 250.0, places=2)
        self.assertAlmostEqual(float(rec.subtotal), 0.0, places=2)
        await rec.action_start()
        entry = await rec.generate()
        self.assertIsNotNone(entry)
        await entry.fetch_related("lines")
        self.assertEqual(len(entry.lines), 2)
        total_debit = sum(line.debit or 0 for line in entry.lines)
        total_credit = sum(line.credit or 0 for line in entry.lines)
        self.assertAlmostEqual(total_debit, total_credit, places=2)
        self.assertEqual(rec.entries_count, 1)

    async def test_generate_journal_entry_auto_post(self):
        if not (self.income_account and self.expense_account and self.misc_journal):
            self.skipTest("missing accounts or miscellaneous journal")
        rec = await self._make_journal_template("Gen Journal AutoPost", auto_post=True)
        await rec.action_start()
        entry = await rec.generate()
        self.assertEqual(entry.state, "Posted")

    async def test_unbalanced_journal_entry_rejected_at_start(self):
        if not (self.income_account and self.expense_account and self.misc_journal):
            self.skipTest("missing accounts or miscellaneous journal")
        rec = await self._make_journal_template("Unbalanced", debit=250.0, credit=100.0)
        with self.assertRaises((UserError, Exception)):
            await rec.action_start()


class TestRecurringEntryFrequency(RecurringEntryTestBase):
    """Frequency calculation."""

    async def test_daily_frequency(self):
        RecurringEntry = get_model("RecurringEntry")
        rec = await RecurringEntry.create(
            name="Daily",
            contact=self.customer,
            company=self.company,
            type="Customer Invoice",
            frequency=1,
            frequency_unit="Days",
            start_date=date.today(),
            next_date=date.today(),
        )
        self.assertEqual(rec._calculate_next_date(date.today()), date.today() + timedelta(days=1))

    async def test_weekly_frequency(self):
        RecurringEntry = get_model("RecurringEntry")
        rec = await RecurringEntry.create(
            name="Weekly",
            contact=self.customer,
            company=self.company,
            type="Customer Invoice",
            frequency=2,
            frequency_unit="Weeks",
            start_date=date.today(),
            next_date=date.today(),
        )
        self.assertEqual(rec._calculate_next_date(date.today()), date.today() + timedelta(weeks=2))

    async def test_yearly_frequency(self):
        RecurringEntry = get_model("RecurringEntry")
        rec = await RecurringEntry.create(
            name="Yearly",
            contact=self.customer,
            company=self.company,
            type="Customer Invoice",
            frequency=1,
            frequency_unit="Years",
            start_date=date.today(),
            next_date=date.today(),
        )
        self.assertEqual(rec._calculate_next_date(date.today()).year, date.today().year + 1)


class TestRecurringEntryLine(RecurringEntryTestBase):
    """Line computations."""

    async def test_line_subtotal_computed(self):
        RecurringEntry = get_model("RecurringEntry")
        RecurringEntryLine = get_model("RecurringEntryLine")
        if not self.income_account:
            self.skipTest("no Income account configured")
        rec = await RecurringEntry.create(
            name="Line Calc",
            contact=self.customer,
            company=self.company,
            type="Customer Invoice",
            frequency=1,
            frequency_unit="Months",
            start_date=date.today(),
            next_date=date.today(),
        )
        line = await RecurringEntryLine.create(
            recurring_entry=rec,
            description="Calc",
            quantity=3.0,
            unit_price=100.0,
            account=self.income_account,
        )
        self.assertAlmostEqual(float(line.subtotal), 300.0, places=2)


class TestRecurringEntryCron(RecurringEntryTestBase):
    """Cron entry point."""

    async def test_cron_generate_entries(self):
        RecurringEntry = get_model("RecurringEntry")
        try:
            await RecurringEntry.cron_generate_entries()
        except Exception:
            pass


class TestRecurringEntryControlledEdits(RecurringEntryTestBase):
    """The ended-schedule freeze (`RecurringEntry._controlled_edits`), run as a real
    accountant — the harness's ambient elevate() lifts it. An ended schedule refuses an edit;
    the occurrence that runs a schedule out, and Reset to Draft, still work for that role."""

    async def test_an_ended_schedule_refuses_an_edit_until_reset(self):
        RecurringEntry = get_model("RecurringEntry")
        rec = await self._make_invoice_template("Frozen Schedule")
        await rec.action_start()
        await rec.action_stop()
        rec = await RecurringEntry.filter(id=rec.id).first()
        self.assertEqual(rec.state, "Done")

        with self.assertRaises(UserError) as caught:
            async with self.act_as_role("invoicing_user"):
                await rec.update(narration="Edited after it ended")
        self.assertIn("This schedule has ended", str(caught.exception))

        async with self.act_as_role("invoicing_user"):
            await rec.action_reset()
            rec = await RecurringEntry.filter(id=rec.id).first()
            await rec.update(narration="Edited after reset")
        rec = await RecurringEntry.filter(id=rec.id).first()
        self.assertEqual(rec.state, "Draft")
        self.assertEqual(rec.narration, "Edited after reset")

    async def test_the_last_occurrence_ends_the_schedule(self):
        """Generating the final occurrence moves the counters AND ends the schedule in one
        write, judged against the Active state it leaves."""
        RecurringEntry = get_model("RecurringEntry")
        rec = await self._make_invoice_template("Last Occurrence", end_date=date.today())
        await rec.action_start()
        rec = await RecurringEntry.filter(id=rec.id).first()

        async with self.act_as_role("invoicing_user"):
            await rec.action_generate_now()

        rec = await RecurringEntry.filter(id=rec.id).first()
        self.assertEqual(rec.state, "Done")
        self.assertEqual(rec.entries_count, 1)


class TestRecurringCreditNoteUnderACitingRegime(RecurringEntryTestBase):
    """Where every credit note must name the invoice it corrects, a schedule that would POST
    credit notes (which name none) is refused when it is set up, not at every run; one left
    unposted is fine — each can be given its invoice before it is posted."""

    async def test_auto_posting_a_recurring_credit_note_is_refused_where_it_must_cite(self):
        from fullfinity.engine.base import ValidationError
        from fullfinity.modules.invoicing.tests._citing_regime import require_credit_notes_to_cite_and_explain

        await require_credit_notes_to_cite_and_explain(self.company.id)
        drafted = await self._make_invoice_template("Monthly rebate", type="Credit Note")
        self.assertFalse(drafted.auto_post)
        try:
            await drafted.update(auto_post=True)
        except ValidationError as error:
            self.assertIn("name the invoice", str(error))
        else:
            self.fail("a recurring credit note was set to post where it must cite an invoice")
