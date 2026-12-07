# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A deferral's books stay whole: a locked period postpones a recognition instead of stopping
the deferral, a running deferral cannot be edited out from under its reclassification, Close
recognizes what is left, a stale second Recognize posts nothing twice, and a foreign-currency
deferral of a whole document moves exactly what the document booked."""
import uuid
from datetime import date, timedelta
from unittest import mock

from fullfinity.engine.base import as_company, get_model, UserError

from fullfinity.enterprise.accounting_deferred.tests.test_deferred import DeferredDocumentBase, DeferredTestBase


class TestLockedPeriodPostponesRecognition(DeferredTestBase):
    async def test_a_line_in_a_locked_period_posts_on_the_first_open_day(self):
        entry = await self._deferred(
            start_date=date(2024, 1, 1), total_amount=300.0, method_number=3,
            deferred_account=self.deferred_rev, recognition_account=self.income,
        )
        await entry.action_confirm()
        lock = date(2024, 2, 15)
        await get_model("CompanyConfig").set_value("fiscal_lock_date", lock, self.company.id)
        await entry.action_recognize()
        entry = await get_model("DeferredEntry").filter(id=entry.id).prefetch_related(
            "lines", "lines__journal_entry").first()
        self.assertEqual(entry.state, "Closed", "a locked period stopped the deferral")
        dates = [line.journal_entry.date for line in sorted(entry.lines, key=lambda l: l.sequence)]
        # Jan 1 and Feb 1 are locked → the first open day; Mar 1 is open.
        self.assertEqual(dates, [lock + timedelta(days=1), lock + timedelta(days=1), date(2024, 3, 1)])


class TestRunningDeferralIsFrozen(DeferredTestBase):
    async def _running(self):
        entry = await self._deferred(
            start_date=date.today() + timedelta(days=40), total_amount=1200.0, method_number=12,
            deferred_account=self.deferred_rev, recognition_account=self.income,
        )
        await entry.action_confirm()
        return await get_model("DeferredEntry").filter(id=entry.id).prefetch_related("lines").first()

    async def test_amounts_accounts_and_schedule_are_refused(self):
        entry = await self._running()
        line = entry.lines[0]
        DeferredRecognitionLine = get_model("DeferredRecognitionLine")
        async with self.act_as_role("invoicing_user", "invoicing_admin"):
            with as_company(self.company.id):
                with self.assertRaises(UserError):
                    await entry.update(total_amount=600.0)
                with self.assertRaises(UserError):
                    await entry.update(deferred_account=self.deferred_exp)
                with self.assertRaises(UserError):
                    await line.update(amount=1.0)
                with self.assertRaises(UserError):
                    await line.delete()
                with self.assertRaises(UserError):
                    await DeferredRecognitionLine.create(
                        deferred=entry.id, recognition_date=date.today(), amount=5.0)
                # The description is not in the books.
                await entry.update(name="Support Plan (renamed)")
        self.assertEqual((await get_model("DeferredEntry").filter(id=entry.id).first()).total_amount, 1200.0)

    async def test_a_draft_schedule_is_still_editable(self):
        entry = await self._deferred(total_amount=300.0, method_number=3)
        await entry.action_compute_schedule()
        entry = await get_model("DeferredEntry").filter(id=entry.id).prefetch_related("lines").first()
        async with self.act_as_role("invoicing_user", "invoicing_admin"):
            with as_company(self.company.id):
                await entry.update(total_amount=600.0)
                await entry.lines[0].update(amount=150.0)


class TestCloseRecognizesTheRemainder(DeferredTestBase):
    async def test_close_books_what_is_left_today(self):
        start = date.today() - timedelta(days=45)
        entry = await self._deferred(
            start_date=start, total_amount=1200.0, method_number=12,
            deferred_account=self.deferred_rev, recognition_account=self.income,
        )
        await entry.action_confirm()
        await entry.action_recognize()
        entry = await get_model("DeferredEntry").filter(id=entry.id).first()
        recognized = entry.recognized_amount
        self.assertGreater(recognized, 0.0)
        result = await entry.action_close()
        self.assertEqual(result["type"], "notify")

        entry = await get_model("DeferredEntry").filter(id=entry.id).prefetch_related(
            "lines", "lines__journal_entry").first()
        self.assertEqual(entry.state, "Closed")
        self.assertAlmostEqual(entry.recognized_amount, 1200.0, places=2)
        self.assertAlmostEqual(entry.deferred_balance, 0.0, places=2)
        self.assertTrue(all(line.state == "Posted" for line in entry.lines))
        last = max(entry.lines, key=lambda l: l.sequence)
        self.assertAlmostEqual(last.amount, 1200.0 - recognized, places=2)
        self.assertEqual(last.journal_entry.date, date.today())
        lines = await get_model("JournalEntryLine").filter(
            account=self.deferred_rev.id, entry__state="Posted").all()
        self.assertEqual(round(sum(l.debit - l.credit for l in lines), 2), 1200.0)


class TestRecognitionIsNotRepeated(DeferredTestBase):
    async def test_a_stale_second_recognize_posts_nothing_again(self):
        """Recognize and the scheduled run reach one entry at once: the second used to read the
        periods the first had just posted as still unposted, and posted them again."""
        DeferredEntry = get_model("DeferredEntry")
        entry = await self._deferred(
            start_date=date.today() - timedelta(days=65), total_amount=600.0, method_number=6,
            deferred_account=self.deferred_rev, recognition_account=self.income,
        )
        await entry.action_confirm()
        stale = await DeferredEntry.filter(id=entry.id).prefetch_related("lines").first()
        self.assertTrue(all(line.state == "Draft" for line in stale.lines))
        fresh = await DeferredEntry.filter(id=entry.id).first()
        await fresh.action_recognize()
        await stale.action_recognize()   # still holds every line as Draft
        lines = await get_model("JournalEntryLine").filter(
            account=self.income.id, entry__state="Posted").all()
        self.assertEqual(round(sum(l.credit for l in lines), 2), 300.0)


class TestScheduledRunActsForTheEntrysCompany(DeferredTestBase):
    async def test_cron_recognizes_each_entry_as_its_company(self):
        DeferredEntry = get_model("DeferredEntry")
        entry = await self._deferred()
        await entry.action_confirm()
        seen = {}
        env = type(self).env

        async def record(self, *args, **kwargs):
            seen[self.id] = env.company_id
            return {}

        with mock.patch.object(DeferredEntry, "action_recognize", record):
            await DeferredEntry.cron_recognize()
        self.assertEqual(seen.get(entry.id), self.company.id)


class TestDeferringByDay(DeferredDocumentBase):
    async def test_defer_over_a_service_period_follows_the_days(self):
        invoice = await self._posted(amount=1200.0)
        entries = await invoice.defer_over(date(2024, 1, 15), end_date=date(2025, 1, 14))
        entry = await get_model("DeferredEntry").filter(id=entries[0].id).prefetch_related("lines").first()
        self.assertEqual(entry.method_period, "By Day")
        lines = sorted(entry.lines, key=lambda l: l.sequence)
        self.assertEqual(lines[0].recognition_date, date(2024, 1, 31))
        self.assertEqual(lines[-1].recognition_date, date(2025, 1, 14))
        self.assertAlmostEqual(sum(l.amount for l in lines), 1200.0, places=2)
        # 17 of 366 days in January, not a twelfth.
        self.assertAlmostEqual(lines[0].amount, round(1200.0 * 17 / 366, 2), places=2)

    async def test_a_slice_before_the_document_is_recognized_on_its_date(self):
        invoice = await self._posted(amount=1200.0)   # dated 2024-01-01
        entries = await invoice.defer_over(date(2023, 11, 1), end_date=date(2024, 10, 31))
        entry = await get_model("DeferredEntry").filter(id=entries[0].id).first()
        await entry.action_recognize()
        entry = await get_model("DeferredEntry").filter(id=entry.id).prefetch_related(
            "lines", "lines__journal_entry").first()
        early = [l for l in entry.lines if l.recognition_date < date(2024, 1, 1)]
        self.assertEqual(len(early), 2)
        self.assertTrue(all(l.journal_entry.date == date(2024, 1, 1) for l in early))


class TestForeignDeferralMovesWhatTheDocumentBooked(DeferredDocumentBase):
    async def test_a_multi_line_foreign_invoice_leaves_no_cent_behind(self):
        Currency = get_model("Currency")
        eur = await Currency.filter(name="EUR").include_archived().first()
        if eur is None:
            eur = await Currency.create(name="EUR", symbol="€", rounding=0.01, active=True)
        else:
            await eur.update(active=True)
        await get_model("CurrencyRate").create(
            currency=eur.id, company=self.company.id, date=date(2023, 12, 1), rate=1.2345)
        FinancialDocument = get_model("FinancialDocument")
        sfx = uuid.uuid4().hex[:4]
        document = (await FinancialDocument.create(
            type="Customer Invoice", contact=self.customer.id, journal=self.sale_journal.id,
            company=self.company.id, currency=eur.id, date=date(2024, 1, 1), reference=sfx,
        ))[0]
        # Two lines of 10.01 on Service Income convert to 12.36 each (24.72); 20.02 converted
        # once is 24.71. The receivable's own drift goes onto the larger line, on another account.
        other = await get_model("Account").create(name="Other Income", code=f"41-{sfx}", type="Income")
        await document.update(lines=[["create", {
            "description": f"Part {i}", "quantity": 1.0, "unit_price": 10.01, "account": self.income.id,
        }] for i in range(2)] + [["create", {
            "description": "Licence", "quantity": 1.0, "unit_price": 40.0, "account": other.id,
        }]])
        await document.post()
        document = await FinancialDocument.filter(id=document.id).first()
        booked = await self._balance(self.income)

        self.assertEqual(booked, 24.72)
        await document.action_defer()
        entry = await get_model("DeferredEntry").filter(
            source_document=document.id, recognition_account=self.income.id).first()
        await entry.update(method_number=3, deferred_account=self.deferred_rev)
        await entry.action_confirm()
        # Right after the reclassification, income holds nothing and the deferral all of it.
        self.assertEqual(await self._balance(self.income), 0.0)
        self.assertEqual(await self._balance(self.deferred_rev), booked)
        await entry.action_recognize()
        self.assertEqual(await self._balance(self.income), booked)
        self.assertEqual(await self._balance(self.deferred_rev), 0.0)
