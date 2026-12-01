# SPDX-License-Identifier: Apache-2.0
import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


async def _week_schedule():
    WS = get_model("WorkSchedule")
    WSL = get_model("WorkScheduleLine")
    sched = await WS.create(name=f"Std {uuid.uuid4().hex[:4]}")
    for day in ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday"]:
        await WSL.create(schedule=sched.id, day_of_week=day, start_time=8.0, end_time=16.0)
    return sched


class TestQatarLeave(TestCase):
    async def _plan(self):
        return await get_model("AccrualPlan").filter(identifier="l10n_qa_accrual_annual").first()

    async def test_statutory_annual_replaces_the_standard_one(self):
        TimeOffType = get_model("TimeOffType")
        annual = await TimeOffType.filter(identifier="l10n_qa_leave_annual").first()
        standard = await TimeOffType.filter(identifier="hr_timeoff_type_annual").include_archived().first()
        await annual.fetch_related("accrual_plan")
        self.assertEqual(annual.accrual_plan.id, (await self._plan()).id)
        self.assertTrue(annual.accrue_liability)
        self.assertEqual(annual.replaces_id, standard.id)

    async def test_three_weeks_a_year_under_five_years(self):
        emp = await get_model("Employee").create(
            name=f"E {uuid.uuid4().hex[:4]}", work_schedule=(await _week_schedule()).id,
            hire_date=date(2024, 1, 1),
        )
        earned = await (await self._plan()).earned_to_date(emp, as_of=date(2025, 1, 1))
        self.assertTrue(20.0 <= earned <= 22.0, earned)

    async def test_four_weeks_a_year_from_five_years(self):
        emp = await get_model("Employee").create(
            name=f"E {uuid.uuid4().hex[:4]}", work_schedule=(await _week_schedule()).id,
            hire_date=date(2019, 1, 1),
        )
        plan = await self._plan()
        year_six = await plan.earned_to_date(emp, as_of=date(2025, 1, 1)) - await plan.earned_to_date(emp, as_of=date(2024, 1, 1))
        self.assertTrue(27.0 <= year_six <= 29.0, year_six)
