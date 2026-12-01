# SPDX-License-Identifier: Apache-2.0
"""Pay by length of leave — the Gulf's sick-leave scales.

A leave type pays its first days in full, the next in part, the rest not at all, counted
across a year; payroll reads each day at its tier. Days are calendar days of leave, as the
laws count them (weekends inside a sick note use up the tiers), but only working days cost
pay. Every figure below is worked by hand.

Run: ./fullfinity-server -c config.yaml test --module hr_payroll -k time_off_pay_tiers
"""
import uuid
from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.hr_payroll.models.payslip import _tier_fractions, _time_off_unpaid


class TestTimeOffPayTiers(TestCase):
    async def setUp(self):
        await super().setUp()
        WS, WSL = get_model("WorkSchedule"), get_model("WorkScheduleLine")
        self.schedule = (await WS.create(name=f"Mon-Fri {uuid.uuid4().hex[:4]}"))[0]
        for day in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]:
            await WSL.create(schedule=self.schedule.id, day_of_week=day, start_time=8.0, end_time=16.0)
        self.employee = (await get_model("Employee").create(
            name=f"E {uuid.uuid4().hex[:4]}", hire_date=date(2020, 1, 1), work_schedule=self.schedule.id,
        ))[0]

    async def _type(self, tiers, year="Year of Service", after=0, carry=0.0, paid=True):
        leave_type = (await get_model("TimeOffType").create(
            name=f"Sick {uuid.uuid4().hex[:4]}", unit="Day", is_paid=paid, allow_negative=True,
            pay_tier_year=year, paid_after_months=after, pay_tier_carry_over=carry,
        ))[0]
        for i, (days, pct) in enumerate(tiers, start=1):
            await get_model("TimeOffPayTier").create(time_off_type=leave_type.id, sequence=i * 10,
                                                     days=days, pay_percent=pct)
        return await get_model("TimeOffType").filter(id=leave_type.id).prefetch_related("pay_tiers").first()

    async def _take(self, leave_type, d_from, d_to):
        R = get_model("TimeOffRequest")
        request = (await R.create(employee=self.employee.id, time_off_type=leave_type.id,
                                  date_from=d_from, date_to=d_to))[0]
        await R.action_approve([await R.filter(id=request.id).first()])

    async def _unpaid(self, d_from, d_to, start=date(2020, 1, 1)):
        return await _time_off_unpaid(self.employee, start, self.schedule, self.employee.company_id, d_from, d_to)

    async def test_full_then_half_then_unpaid(self):
        sick = await self._type([(2, 100), (2, 50)])
        await self._take(sick, date(2024, 3, 4), date(2024, 3, 8))  # Mon-Fri
        # Mon, Tue full; Wed, Thu half; Fri past the tiers, unpaid: 0 + 0 + .5 + .5 + 1.
        self.assertEqual(await self._unpaid(date(2024, 3, 1), date(2024, 3, 31)), (2.0, 1.0))

    async def test_a_weekend_inside_the_leave_uses_up_the_tiers(self):
        sick = await self._type([(2, 100), (2, 50)])
        await self._take(sick, date(2024, 3, 8), date(2024, 3, 11))  # Fri-Mon
        # Fri full, Sat full (not a working day), Sun half (not a working day), Mon half.
        self.assertEqual(await self._unpaid(date(2024, 3, 1), date(2024, 3, 31)), (0.5, 0.0))

    async def test_leave_before_the_qualifying_service_is_unpaid(self):
        sick = await self._type([(15, 100)], after=3)
        await self._take(sick, date(2020, 2, 3), date(2020, 2, 4))  # a month in
        self.assertEqual(await self._unpaid(date(2020, 2, 1), date(2020, 2, 29)), (2.0, 2.0))
        await self._take(sick, date(2020, 5, 4), date(2020, 5, 5))  # past three months
        self.assertEqual(await self._unpaid(date(2020, 5, 1), date(2020, 5, 31)), (0.0, 0.0))

    async def test_the_tiers_start_again_each_year_of_service(self):
        sick = await self._type([(2, 100)])
        await self._take(sick, date(2023, 12, 25), date(2023, 12, 27))  # year 4: Mon-Wed
        await self._take(sick, date(2024, 1, 1), date(2024, 1, 1))      # year 5 begins 1 Jan
        self.assertEqual(await self._unpaid(date(2023, 12, 1), date(2023, 12, 31)), (1.0, 1.0))
        self.assertEqual(await self._unpaid(date(2024, 1, 1), date(2024, 1, 31)), (0.0, 0.0))

    async def test_a_year_from_the_first_day_of_leave(self):
        # Saudi Art. 117: the year begins on the first sick day, not on 1 January.
        sick = await self._type([(2, 100)], year="Year From First Day of Leave")
        await self._take(sick, date(2024, 6, 3), date(2024, 6, 3))
        await self._take(sick, date(2025, 1, 6), date(2025, 1, 7))  # same year: one day left
        self.assertEqual(await self._unpaid(date(2025, 1, 1), date(2025, 1, 31)), (1.0, 1.0))
        await self._take(sick, date(2025, 6, 9), date(2025, 6, 10))  # a new year from 3 June
        self.assertEqual(await self._unpaid(date(2025, 6, 1), date(2025, 6, 30)), (0.0, 0.0))

    async def test_unused_paid_days_carry_over_to_a_cap(self):
        # Bahrain Art. 65: the unused balance accumulates, up to a ceiling.
        sick = await self._type([(2, 100)], carry=3)
        # No sick leave in service years 1-3: 2 + 2 + 2 unused, capped at 3 carried.
        await self._take(sick, date(2023, 1, 2), date(2023, 1, 6))  # year 4: Mon-Fri
        # 2 of its own + 3 carried = 5 full days.
        self.assertEqual(await self._unpaid(date(2023, 1, 1), date(2023, 1, 31)), (0.0, 0.0))

    async def test_an_unpaid_type_counts_each_day_in_its_own_month(self):
        unpaid = await self._type([], paid=False)
        await self._take(unpaid, date(2024, 1, 29), date(2024, 2, 2))  # Mon 29 Jan - Fri 2 Feb
        self.assertEqual(await self._unpaid(date(2024, 1, 1), date(2024, 1, 31)), (3.0, 3.0))
        self.assertEqual(await self._unpaid(date(2024, 2, 1), date(2024, 2, 29)), (2.0, 2.0))

    async def test_a_paid_type_without_tiers_costs_nothing(self):
        annual = await self._type([])
        await self._take(annual, date(2024, 3, 4), date(2024, 3, 8))
        self.assertEqual(await self._unpaid(date(2024, 3, 1), date(2024, 3, 31)), (0.0, 0.0))

    async def test_the_payslip_pays_a_half_day_as_a_half(self):
        S, C = get_model("SalaryStructure"), get_model("SalaryComponent")
        structure = (await S.create(name=f"Std {uuid.uuid4().hex[:4]}", verified=True))[0]
        await C.create(structure=structure.id, name="Basic", code="basic", component_type="Base",
                       amount_type="Code", formula="wage * paid_days / working_days", sequence=10)
        Contract = get_model("Contract")
        contract = (await Contract.create(employee=self.employee.id, date_start=date(2020, 1, 1), wage=2100,
                                          work_schedule=self.schedule.id, salary_structure=structure.id))[0]
        await Contract.action_run([await Contract.filter(id=contract.id).first()])
        sick = await self._type([(2, 100), (2, 50)])
        await self._take(sick, date(2024, 3, 4), date(2024, 3, 8))  # 2 days unpaid in all
        P = get_model("Payslip")
        slip = (await P.create(employee=self.employee.id, contract=contract.id,
                               date_from=date(2024, 3, 1), date_to=date(2024, 3, 31)))[0]
        await P.action_compute([await P.filter(id=slip.id).first()])
        slip = await P.filter(id=slip.id).first()
        # March 2024 has 21 working days; 2 of them unpaid: 2,100 × 19 / 21.
        self.assertEqual((slip.working_days, slip.paid_days, slip.gross), (21.0, 19.0, 1900.0))
