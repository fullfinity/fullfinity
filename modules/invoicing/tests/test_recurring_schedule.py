# SPDX-License-Identifier: Apache-2.0
"""How a recurring schedule walks its dates, and what the cron does when it falls behind or fails.

- Dates are counted from the start date, so a schedule anchored on the 31st comes back to the
  31st after February instead of drifting to the 28th for good.
- A cron that runs late generates every occurrence it owes up to the end date — including the
  last ones, after the end date itself has passed — before marking the schedule Done.
- A generation that fails part-way (the auto-post refused) leaves nothing behind: no orphan
  draft, no counter moved, so the next run retries instead of raising a duplicate.
"""
import uuid
from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class RecurringScheduleBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.company = await get_model("Company").filter().first()
        cls.customer = await get_model("Contact").create(name="Schedule Customer", is_customer=True)
        cls.income_account = await get_model("Account").filter(type__eq="Income").first()

    async def _schedule(self, start, next_date, end_date=None, journal=None, auto_post=False):
        RecurringEntry = get_model("RecurringEntry")
        rec = await RecurringEntry.create(
            name=f"Schedule {uuid.uuid4().hex[:6]}",
            contact=self.customer,
            company=self.company,
            type="Customer Invoice",
            frequency=1,
            frequency_unit="Months",
            start_date=start,
            next_date=next_date,
            end_date=end_date,
            auto_post=auto_post,
            **({"journal": journal} if journal else {}),
        )
        await get_model("RecurringEntryLine").create(
            recurring_entry=rec, description="Monthly fee", quantity=1.0, unit_price=100.0,
            account=self.income_account,
        )
        await rec.action_start()
        return rec

    async def _generated(self, rec):
        return await get_model("FinancialDocument").filter(recurring_entry=rec.id).order_by("date ASC").all()


class TestScheduleDates(RecurringScheduleBase):
    async def test_month_end_anchor_does_not_drift(self):
        rec = await self._schedule(date(2025, 1, 31), date(2025, 1, 31))
        self.assertEqual(rec._calculate_next_date(date(2025, 1, 31)), date(2025, 2, 28))
        # From February's clamped date, March is the 31st again — not the 28th.
        self.assertEqual(rec._calculate_next_date(date(2025, 2, 28)), date(2025, 3, 31))
        self.assertEqual(rec._calculate_next_date(date(2025, 3, 31)), date(2025, 4, 30))
        self.assertEqual(rec._calculate_next_date(date(2025, 4, 30)), date(2025, 5, 31))


class TestScheduleCron(RecurringScheduleBase):
    async def test_late_cron_generates_every_owed_occurrence_then_closes(self):
        rec = await self._schedule(date(2025, 1, 31), date(2025, 2, 28), end_date=date(2025, 3, 31))
        await get_model("RecurringEntry").cron_generate_entries()

        documents = await self._generated(rec)
        self.assertEqual([d.date for d in documents], [date(2025, 2, 28), date(2025, 3, 31)])
        rec = await get_model("RecurringEntry").filter(id=rec.id).first()
        self.assertEqual(rec.state, "Done")
        self.assertEqual(rec.entries_count, 2)

    async def test_failed_auto_post_leaves_nothing_and_does_not_duplicate(self):
        Sequence = get_model("Sequence")
        sfx = uuid.uuid4().hex[:6]
        # A sale journal with no default (receivable) account: the document is created, then
        # posting it refuses.
        journal = await get_model("Journal").create(
            name=f"No Receivable {sfx}",
            type="Sale",
            company=self.company.id,
            numbering_sequence=(await Sequence.create(
                identifier=f"rec_fail_{sfx}", prefix=f"RF-{sfx}-", size=4, next_number=1
            )).id,
        )
        rec = await self._schedule(date(2025, 1, 1), date(2025, 1, 1), journal=journal, auto_post=True)

        RecurringEntry = get_model("RecurringEntry")
        await RecurringEntry.cron_generate_entries()
        await RecurringEntry.cron_generate_entries()

        self.assertEqual(await self._generated(rec), [])
        rec = await RecurringEntry.filter(id=rec.id).first()
        self.assertEqual(rec.next_date, date(2025, 1, 1))
        self.assertEqual(rec.entries_count, 0)
        self.assertEqual(rec.state, "Active")
        # The schedule still reads Active while producing nothing: the failure is written on it,
        # once — two runs failing the same way leave one standing note, not one a day.
        notes = await get_model("Message").filter(
            model="RecurringEntry", document=rec.id, message_type="Note").all()
        self.assertEqual(len(notes), 1, "the repeating failure is not on the schedule exactly once")
