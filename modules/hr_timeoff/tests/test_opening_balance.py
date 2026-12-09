# SPDX-License-Identifier: Apache-2.0
"""An Opening Balance STATES the balance on its date — what an employee really had when the
company started on Fullfinity — instead of adding to it.

Before it existed, an employee hired in 2018 whose company started on Fullfinity in 2026 was
credited eight years of accrual with nothing taken; the only fix was an Adjustment nobody
could work out, which the Balances screen then showed as time given or taken.

Run with:
    ./fullfinity-server -c config.yaml test --module hr_timeoff -k opening_balance
"""
from datetime import date, timedelta

from fullfinity.engine.base import ValidationError, company_today, get_model
from fullfinity.modules.hr_timeoff.tests.test_hr_timeoff import MON, WED, LeaveTestBase

HIRED = date(2018, 1, 1)
D = date(2026, 1, 1)                       # the cut-over day
ONE_A_DAY = [{"start_after_months": 0, "rate": 365.25, "rate_period": "Year"}]   # 1/calendar day


class OpeningBalanceBase(LeaveTestBase):
    async def _entry(self, emp, ltype, qty, when, source="Request"):
        return await get_model("TimeOffLedger").create(
            employee=emp.id, time_off_type=ltype.id, quantity=qty, source=source, date=when)

    async def _opening(self, emp, ltype, qty, when):
        return await self._entry(emp, ltype, qty, when, source="Opening Balance")

    async def _accruing(self, cap=0.0, **vals):
        plan = await self._plan(method="Calendar Day", cap=cap, levels=ONE_A_DAY)
        return await self._type(accrual_plan=plan.id, allow_negative=True, **vals)


class TestOpeningBalanceWithAccrual(OpeningBalanceBase):
    async def test_the_opening_is_the_balance_and_accrual_runs_from_its_date(self):
        emp = await self._emp(hire_date=HIRED)
        ltype = await self._accruing()
        self.assertGreater(await self._balance(emp, ltype, D), 2900)   # eight years, untouched
        await self._opening(emp, ltype, 10, D)
        self.assertEqual(await self._balance(emp, ltype, D), 10.0)
        self.assertEqual(await self._balance(emp, ltype, D + timedelta(days=30)), 40.0)

    async def test_an_opening_below_the_cap_accrues_up_to_it(self):
        emp = await self._emp(hire_date=HIRED)
        ltype = await self._accruing(cap=50.0)
        await self._opening(emp, ltype, 40, D)
        self.assertEqual(await self._balance(emp, ltype, D + timedelta(days=5)), 45.0)
        self.assertEqual(await self._balance(emp, ltype, D + timedelta(days=20)), 50.0)

    async def test_an_opening_above_the_cap_pauses_accrual_until_leave_brings_it_down(self):
        emp = await self._emp(hire_date=HIRED)
        ltype = await self._accruing(cap=50.0)
        await self._opening(emp, ltype, 70, D)
        self.assertEqual(await self._balance(emp, ltype, D + timedelta(days=5)), 70.0)
        await self._entry(emp, ltype, -30, D + timedelta(days=10))
        # 40 after the leave, then twenty days of accrual stop at the cap.
        self.assertEqual(await self._balance(emp, ltype, D + timedelta(days=15)), 45.0)
        self.assertEqual(await self._balance(emp, ltype, D + timedelta(days=30)), 50.0)

    async def test_entries_before_the_opening_are_superseded_and_later_ones_apply(self):
        emp = await self._emp(hire_date=HIRED)
        ltype = await self._accruing()
        await self._entry(emp, ltype, 100, D - timedelta(days=10), source="Allocation")
        await self._entry(emp, ltype, -5, D - timedelta(days=3))
        await self._entry(emp, ltype, -2, D)                        # on the day: already in it
        await self._opening(emp, ltype, 10, D)
        await self._entry(emp, ltype, -3, D + timedelta(days=2))
        self.assertEqual(await self._balance(emp, ltype, D + timedelta(days=10)), 17.0)
        # Leave approved for later still counts against the balance, as it always has.
        await self._entry(emp, ltype, -4, D + timedelta(days=60))
        self.assertEqual(await self._balance(emp, ltype, D + timedelta(days=10)), 13.0)


class TestOpeningBalanceWithoutAccrual(OpeningBalanceBase):
    async def test_opening_plus_later_allocations_less_later_leave(self):
        emp = await self._emp()
        ltype = await self._type(allow_negative=True)
        await self._entry(emp, ltype, 20, D - timedelta(days=30), source="Allocation")
        await self._opening(emp, ltype, 8, D)
        await self._entry(emp, ltype, 2, D + timedelta(days=1), source="Allocation")
        await self._entry(emp, ltype, -3, D + timedelta(days=5))
        self.assertEqual(await self._balance(emp, ltype, D + timedelta(days=10)), 7.0)
        # Before the opening it does not exist yet: the movements add up as they always did.
        self.assertEqual(await self._balance(emp, ltype, D - timedelta(days=1)), 19.0)

    async def test_an_opening_covers_a_request_it_is_approved_against(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id)
        ltype = await self._type(unit="Day")                         # no negative balance
        LR = get_model("TimeOffRequest")
        await self._opening(emp, ltype, 5, MON - timedelta(days=1))
        req = await self._request(emp, ltype, MON, WED)              # 3 working days
        await LR.action_approve([await LR.filter(id=req.id).first()])
        self.assertEqual(await self._balance(emp, ltype, WED), 2.0)


class TestRebaselining(OpeningBalanceBase):
    async def test_the_latest_opening_on_or_before_the_date_wins(self):
        emp = await self._emp()
        ltype = await self._type(allow_negative=True)
        d1, d2 = D, D + timedelta(days=90)
        await self._entry(emp, ltype, 3, d1 - timedelta(days=10), source="Allocation")
        await self._opening(emp, ltype, 10, d1)
        await self._entry(emp, ltype, 1, d1 + timedelta(days=1), source="Allocation")
        await self._opening(emp, ltype, 4, d2)
        await self._entry(emp, ltype, -1, d2 + timedelta(days=1))
        # Before the first opening: no openings at all, every movement summed.
        self.assertEqual(await self._balance(emp, ltype, d1 - timedelta(days=1)), 3.0)
        # Between the two: the first, plus what came after it (the later leave included).
        self.assertEqual(await self._balance(emp, ltype, d1 + timedelta(days=5)), 10.0)
        # After the second: it alone, plus what came after it.
        self.assertEqual(await self._balance(emp, ltype, d2 + timedelta(days=5)), 3.0)

    async def test_with_accrual_before_the_first_opening_nothing_changes(self):
        emp = await self._emp(hire_date=HIRED)
        ltype = await self._accruing(cap=30.0)
        before = await self._balance(emp, ltype, D - timedelta(days=1))
        await self._opening(emp, ltype, 5, D)
        self.assertEqual(await self._balance(emp, ltype, D - timedelta(days=1)), before)

    async def test_two_openings_on_one_day_are_refused(self):
        emp = await self._emp()
        ltype = await self._type()
        await self._opening(emp, ltype, 10, D)
        with self.assertRaises(ValidationError):
            await self._opening(emp, ltype, 12, D)
        # Another type, or another day, is a different opening.
        await self._opening(emp, await self._type(), 12, D)
        await self._opening(emp, ltype, 12, D + timedelta(days=1))


class TestBalancesScreenShowsTheOpening(OpeningBalanceBase):
    async def _row(self, emp, ltype):
        result = await (await get_model("TimeOffBalance").new({})).ui_balances()
        rows = [r for r in result["rows"]
                if r["employee"]["id"] == emp.id and r["time_off_type"]["id"] == ltype.id]
        self.assertEqual(len(rows), 1, result["rows"])
        return rows[0]

    async def test_the_columns_add_up_and_the_opening_is_neither_given_nor_taken(self):
        emp = await self._emp(hire_date=HIRED)
        ltype = await self._accruing()
        today = await company_today(emp.company_id)
        await self._entry(emp, ltype, 50, today - timedelta(days=60), source="Allocation")
        await self._entry(emp, ltype, -20, today - timedelta(days=45))
        await self._opening(emp, ltype, 10, today - timedelta(days=30))
        await self._entry(emp, ltype, 2, today - timedelta(days=10), source="Allocation")
        await self._entry(emp, ltype, -3, today - timedelta(days=5))
        row = await self._row(emp, ltype)
        self.assertEqual(row["opening"], 10.0)
        self.assertEqual(row["allocated"], 2.0)
        self.assertEqual(row["taken"], 3.0)
        self.assertEqual(row["accrued"], 30.0)
        self.assertEqual(row["available"], await self._balance(emp, ltype))
        self.assertEqual(row["available"],
                         row["opening"] + row["accrued"] + row["allocated"] - row["taken"])

    async def test_a_type_without_accrual_shows_its_opening(self):
        emp = await self._emp()
        ltype = await self._type(allow_negative=True)
        today = await company_today(emp.company_id)
        await self._opening(emp, ltype, 6, today - timedelta(days=30))
        await self._entry(emp, ltype, -1, today - timedelta(days=2))
        row = await self._row(emp, ltype)
        self.assertEqual((row["opening"], row["accrued"], row["allocated"], row["taken"],
                          row["available"]), (6.0, 0.0, 0.0, 1.0, 5.0))

    async def test_without_an_opening_the_column_is_blank(self):
        emp = await self._emp()
        ltype = await self._type()
        await self._allocate(emp, ltype, 4)
        row = await self._row(emp, ltype)
        self.assertIsNone(row["opening"])
        self.assertEqual((row["allocated"], row["available"]), (4.0, 4.0))


class TestExistingBalancesAreUnchanged(OpeningBalanceBase):
    """A ledger with no opening entries balances exactly as the sum + accrual it always was."""

    async def test_no_opening_means_the_old_answer(self):
        emp = await self._emp(hire_date=HIRED)
        capped = await self._accruing(cap=20.0)
        uncapped = await self._accruing()
        manual = await self._type(allow_negative=True)
        for ltype in (capped, uncapped, manual):
            await self._entry(emp, ltype, 5, D - timedelta(days=100), source="Allocation")
            await self._entry(emp, ltype, -8, D - timedelta(days=20))
            await self._entry(emp, ltype, -1, D + timedelta(days=400))
        as_of = D
        plan = (await get_model("TimeOffType").filter(id=uncapped.id)
                .prefetch_related("accrual_plan").first()).accrual_plan
        earned = await plan._earned_uncapped(emp, as_of)
        self.assertEqual(await self._balance(emp, uncapped, as_of), round(earned + 5 - 8 - 1, 2))
        self.assertEqual(await self._balance(emp, manual, as_of), -4.0)
        # Capped: full at the cap by the allocation, −8 refills to the cap within days,
        # then the future leave comes off it.
        self.assertEqual(await self._balance(emp, capped, as_of), 19.0)


class TestOpeningBalancesImport(OpeningBalanceBase):
    """A migration records one opening per employee and type, so they arrive as a spreadsheet
    through the list's import — by name, with the source as its readable text."""

    async def test_a_spreadsheet_of_openings_imports_and_sets_the_balances(self):
        from fullfinity.engine.api.api import import_file
        emp = await self._emp(hire_date=HIRED)
        ltype = await self._accruing()
        body = {
            "fields": ["employee", "time_off_type", "date", "quantity", "source"],
            "data": [
                ["Employee", "Time Off Type", "Date", "Quantity", "Source"],
                [emp.name, ltype.name, "01/01/2026", "14", "Opening Balance"],
            ],
            "date_format": "MM/DD/YYYY",
        }
        result = await import_file("TimeOffLedger", body)
        self.assertEqual(result["summary"]["created"], 1, result)
        self.assertEqual(result["summary"]["errors"], 0, result)
        self.assertEqual(await self._balance(emp, ltype, D), 14.0)

        # The same file again is refused row by row: one opening per employee, type and day.
        again = await import_file("TimeOffLedger", body)
        self.assertEqual(again["summary"]["created"], 0, again)
        self.assertEqual(again["summary"]["errors"], 1, again)
        self.assertEqual(await self._balance(emp, ltype, D), 14.0)
