# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError, ValidationError


class DeferredTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        Company = get_model("Company")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")

        sfx = str(uuid.uuid4())[:6]
        cls.usd = await Currency.filter(name="USD").first()
        cls.company = await Company.create(name=f"Deferred Co {sfx}", currency=cls.usd.id)
        cls.deferred_rev = await Account.create(name="Deferred Revenue", code=f"24-{sfx}", type="Current Liability")
        cls.income = await Account.create(name="Service Income", code=f"40-{sfx}", type="Income")
        cls.deferred_exp = await Account.create(name="Prepaid Expense", code=f"14-{sfx}", type="Prepayments")
        cls.expense = await Account.create(name="Insurance Expense", code=f"60-{sfx}", type="Expense")
        cls.bank = await Account.create(name="Bank", code=f"10-{sfx}", type="Bank and Cash")

        seq = await Sequence.create(identifier=f"deferred_misc_{sfx}", prefix="MISC-", size=4, next_number=1)
        cls.journal = await Journal.create(
            name=f"Misc {sfx}",
            type="Miscellaneous",
            default_account=cls.bank.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=seq.id,
        )

    async def _deferred(self, **kwargs):
        DeferredEntry = get_model("DeferredEntry")
        defaults = dict(
            name="Support Plan",
            deferral_type="Revenue",
            start_date=date(2024, 1, 1),  # well in the past → every period is due
            total_amount=1200.0,
            method_number=12,
            method_period="Monthly",
            company=self.company,
            currency=self.usd,
            journal=self.journal,
        )
        defaults.update(kwargs)
        return await DeferredEntry.create(**defaults)


class TestDeferredSchedule(DeferredTestBase):
    async def test_confirm_builds_even_monthly_schedule(self):
        entry = await self._deferred(total_amount=1200.0, method_number=12)
        await entry.action_confirm()

        DeferredEntry = get_model("DeferredEntry")
        entry = await DeferredEntry.filter(id=entry.id).prefetch_related("lines").first()
        self.assertEqual(entry.state, "Running")

        lines = sorted(entry.lines, key=lambda l: l.sequence)
        self.assertEqual(len(lines), 12)
        for line in lines:
            self.assertAlmostEqual(line.amount, 100.0, places=2)  # 1200 / 12
        self.assertAlmostEqual(lines[-1].cumulative, 1200.0, places=2)
        self.assertAlmostEqual(lines[-1].remaining, 0.0, places=2)
        # First recognition on the start date; second one month later.
        self.assertEqual(lines[0].recognition_date, date(2024, 1, 1))
        self.assertEqual(lines[1].recognition_date, date(2024, 2, 1))

    async def test_rounding_absorbed_in_last_period(self):
        entry = await self._deferred(total_amount=1000.0, method_number=3)
        await entry.action_confirm()

        DeferredEntry = get_model("DeferredEntry")
        entry = await DeferredEntry.filter(id=entry.id).prefetch_related("lines").first()
        total = round(sum(l.amount for l in entry.lines), 2)
        self.assertAlmostEqual(total, 1000.0, places=2)  # exact despite 1000/3 = 333.33…
        amounts = [l.amount for l in sorted(entry.lines, key=lambda l: l.sequence)]
        self.assertAlmostEqual(amounts[0], 333.33, places=2)
        self.assertAlmostEqual(amounts[-1], 333.34, places=2)  # last absorbs the remainder

    async def test_zero_periods_rejected(self):
        with self.assertRaises(ValidationError):
            await self._deferred(method_number=0)


class TestDeferredRecognition(DeferredTestBase):
    async def test_revenue_debits_deferral_credits_income(self):
        entry = await self._deferred(
            deferral_type="Revenue",
            total_amount=1200.0,
            method_number=12,
            deferred_account=self.deferred_rev,
            recognition_account=self.income,
        )
        await entry.action_confirm()
        await entry.action_recognize()

        DeferredEntry = get_model("DeferredEntry")
        JournalEntry = get_model("JournalEntry")
        entry = await DeferredEntry.filter(id=entry.id).prefetch_related("lines").first()
        posted = [l for l in entry.lines if l.state == "Posted"]
        self.assertEqual(len(posted), 12)  # all past-dated → all recognized
        self.assertEqual(entry.state, "Closed")
        self.assertAlmostEqual(entry.recognized_amount, 1200.0, places=2)
        self.assertAlmostEqual(entry.deferred_balance, 0.0, places=2)

        je = await JournalEntry.filter(id=posted[0].journal_entry_id).prefetch_related("lines").first()
        self.assertEqual(je.state, "Posted")
        self.assertAlmostEqual(je.total_debit, je.total_credit, places=2)
        # The entry names its source, so a search of Journal Entries finds it.
        self.assertIn(entry.name, je.reference or "")
        by_account = {l.account_id: l for l in je.lines}
        # Revenue recognition: Dr Deferred Revenue (liability ↓), Cr Income (↑)
        self.assertGreater(by_account[self.deferred_rev.id].debit, 0)
        self.assertGreater(by_account[self.income.id].credit, 0)

    async def test_expense_debits_expense_credits_deferral(self):
        entry = await self._deferred(
            deferral_type="Expense",
            total_amount=1200.0,
            method_number=12,
            deferred_account=self.deferred_exp,
            recognition_account=self.expense,
        )
        await entry.action_confirm()
        await entry.action_recognize()

        DeferredEntry = get_model("DeferredEntry")
        JournalEntry = get_model("JournalEntry")
        entry = await DeferredEntry.filter(id=entry.id).prefetch_related("lines").first()
        posted = [l for l in entry.lines if l.state == "Posted"]
        self.assertEqual(len(posted), 12)
        self.assertEqual(entry.state, "Closed")

        je = await JournalEntry.filter(id=posted[0].journal_entry_id).prefetch_related("lines").first()
        by_account = {l.account_id: l for l in je.lines}
        # Expense recognition: Dr Expense (↑), Cr Prepaid/Deferred Expense (asset ↓)
        self.assertGreater(by_account[self.expense.id].debit, 0)
        self.assertGreater(by_account[self.deferred_exp.id].credit, 0)

    async def test_blank_accounts_resolve_from_roles(self):
        # No explicit accounts → resolve deferred_revenue / default_income roles (shipped in data/).
        entry = await self._deferred(deferral_type="Revenue", total_amount=600.0, method_number=6)
        await entry.action_confirm()
        result = await entry.action_recognize()
        self.assertIn("Recognized", result["message"])
        DeferredEntry = get_model("DeferredEntry")
        entry = await DeferredEntry.filter(id=entry.id).prefetch_related("lines").first()
        self.assertTrue(all(l.state == "Posted" for l in entry.lines))

    async def test_cannot_rebuild_after_posting(self):
        entry = await self._deferred(total_amount=1200.0, method_number=12,
                                     deferred_account=self.deferred_rev, recognition_account=self.income)
        await entry.action_confirm()
        await entry.action_recognize()
        with self.assertRaises(UserError):
            await entry.action_compute_schedule()  # Running + posted lines → refused


class DeferredDocumentBase(DeferredTestBase):
    """Deferring a POSTED invoice: the document already booked its net into income, so the
    deferral must move it out before recognition brings it back."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        sfx = uuid.uuid4().hex[:6]
        cls.receivable = await Account.create(
            name="Receivable", code=f"12-{sfx}", type="Receivable", reconcile=True
        )
        cls.sale_journal = await Journal.create(
            name=f"Sales {sfx}", type="Sale", default_account=cls.receivable.id,
            company=cls.company.id, currency=cls.usd.id,
            numbering_sequence=(await Sequence.create(
                identifier=f"deferred_sale_{sfx}", prefix=f"DS-{sfx}-", size=4, next_number=1
            )).id,
        )
        cls.customer = await get_model("Contact").create(
            name=f"Deferral Customer {sfx}", is_customer=True, entity_type="Company"
        )

    async def _posted(self, type="Customer Invoice", amount=1200.0):
        FinancialDocument = get_model("FinancialDocument")
        document = (await FinancialDocument.create(
            type=type, contact=self.customer.id, journal=self.sale_journal.id,
            company=self.company.id, currency=self.usd.id, date=date(2024, 1, 1),
        ))[0]
        await document.update(lines=[["create", {
            "description": "Annual support", "quantity": 1.0, "unit_price": amount,
            "account": self.income.id,
        }]])
        await document.post()
        return await FinancialDocument.filter(id=document.id).first()

    async def _defer(self, document, periods=2):
        DeferredEntry = get_model("DeferredEntry")
        await document.action_defer()
        entry = await DeferredEntry.filter(source_document=document.id).first()
        await entry.update(method_number=periods, deferred_account=self.deferred_rev)
        await entry.action_confirm()
        await entry.action_recognize()
        return await DeferredEntry.filter(id=entry.id).first()

    async def _balance(self, account):
        """Credit-positive balance of an account over posted journal items."""
        lines = await get_model("JournalEntryLine").filter(
            account=account.id, entry__state="Posted"
        ).all()
        return round(sum(l.credit - l.debit for l in lines), 2)


class TestDeferringADocument(DeferredDocumentBase):
    async def test_invoice_income_is_recognized_once(self):
        invoice = await self._posted(amount=1200.0)
        entry = await self._defer(invoice, periods=2)
        self.assertEqual(entry.state, "Closed")
        self.assertIsNotNone(entry.reclass_entry_id)
        # Income carries the invoice once, not the invoice plus every recognition.
        self.assertEqual(await self._balance(self.income), 1200.0)
        # The deferral account is fully drawn down — not left at -1,200.
        self.assertEqual(await self._balance(self.deferred_rev), 0.0)

    async def test_credit_note_stays_a_refund(self):
        credit_note = await self._posted(type="Credit Note", amount=1200.0)
        entry = await self._defer(credit_note, periods=2)
        self.assertAlmostEqual(entry.total_amount, -1200.0, places=2)
        # Income is reduced by the refund — recognition did not credit it back to zero.
        self.assertEqual(await self._balance(self.income), -1200.0)
        self.assertEqual(await self._balance(self.deferred_rev), 0.0)

    async def test_a_document_is_deferred_once(self):
        invoice = await self._posted(amount=1200.0)
        await self._defer(invoice, periods=2)
        with self.assertRaises(UserError):
            await invoice.action_defer()

        # Nor can a second entry pointing at the same document be confirmed.
        duplicate = await self._deferred(
            source_document=invoice, total_amount=1200.0, method_number=2,
            recognition_account=self.income, deferred_account=self.deferred_rev,
        )
        with self.assertRaises(UserError):
            await duplicate.action_confirm()
        self.assertEqual(await self._balance(self.income), 1200.0)


class TestDeferredCurrency(DeferredTestBase):
    async def test_foreign_currency_books_in_the_company_currency(self):
        Currency = get_model("Currency")
        eur = await Currency.filter(name="EUR").include_archived().first()
        if eur is None:
            eur = await Currency.create(name="EUR", symbol="€", rounding=0.01, active=True)
        else:
            await eur.update(active=True)
        await get_model("CurrencyRate").create(
            currency=eur.id, company=self.company.id, date=date(2023, 12, 1), rate=2.0
        )
        entry = await self._deferred(
            currency=eur, total_amount=1000.0, method_number=2,
            deferred_account=self.deferred_rev, recognition_account=self.income,
        )
        await entry.action_confirm()
        await entry.action_recognize()

        lines = await get_model("JournalEntryLine").filter(
            account=self.income.id, entry__state="Posted"
        ).all()
        self.assertEqual(len(lines), 2)
        self.assertEqual(round(sum(l.credit for l in lines), 2), 2000.0)  # 1,000 EUR at 2.0
        self.assertEqual(round(sum(l.amount_currency for l in lines), 2), -1000.0)
        self.assertTrue(all(l.currency_id == eur.id for l in lines))


class TestRecognitionDates(DeferredTestBase):
    async def test_month_end_start_does_not_drift(self):
        entry = await self._deferred(start_date=date(2024, 1, 31), total_amount=400.0, method_number=4)
        await entry.action_compute_schedule()
        DeferredEntry = get_model("DeferredEntry")
        entry = await DeferredEntry.filter(id=entry.id).prefetch_related("lines").first()
        dates = [l.recognition_date for l in sorted(entry.lines, key=lambda l: l.sequence)]
        self.assertEqual(
            dates, [date(2024, 1, 31), date(2024, 2, 29), date(2024, 3, 31), date(2024, 4, 30)]
        )


class TestRecognitionFailureIsVisible(DeferredTestBase):
    async def test_a_repeating_recognition_failure_is_written_on_the_entry_once(self):
        """The cron retries a failed entry every run, but a fault that repeats leaves revenue
        unrecognized at close. It used to reach the log alone."""
        from unittest import mock

        DeferredEntry = get_model("DeferredEntry")
        entry = await self._deferred()
        await entry.action_confirm()

        async def failing(self, *args, **kwargs):
            raise RuntimeError("the period is locked")

        with mock.patch.object(DeferredEntry, "action_recognize", failing):
            await DeferredEntry.cron_recognize()
            await DeferredEntry.cron_recognize()

        notes = await get_model("Message").filter(
            model="DeferredEntry", document=entry.id, message_type="Note").all()
        self.assertEqual(len(notes), 1, "the failure is not on the entry exactly once")
        self.assertIn("the period is locked", notes[0].content)


class TestDeferralInThreeDecimalCurrency(TestCase):
    """A dinar deferral is scheduled in fils (0.001). Rounded to cents, 1,234.567 was
    scheduled as 1,234.57: the reclassification moved 1,234.567 into the deferral account
    and recognition took 1,234.570 back out, leaving it 0.003 overdrawn for good."""

    async def test_schedule_is_rounded_to_the_entry_currency(self):
        from datetime import date
        bhd = await get_model("Currency").filter(name="BHD").include_archived().first()
        entry = await get_model("DeferredEntry").new({
            "name": "Dinar support", "total_amount": 1234.567, "method_number": 12,
            "method_period": "Monthly", "start_date": date(2026, 1, 15), "currency": bhd,
        })
        amounts = entry._schedule_amounts(1234.567, 12)
        self.assertEqual(round(amounts[0], 6), 102.881)
        self.assertEqual(round(sum(amounts), 6), 1234.567)
        entry.method_period = "By Day"
        entry.end_date = date(2026, 6, 20)
        daily = entry._daily_schedule(1234.567)
        self.assertEqual(round(sum(a for _d, a in daily), 6), 1234.567)
        for _when, amount in daily:
            self.assertEqual(round(amount, 3), round(amount, 6))
