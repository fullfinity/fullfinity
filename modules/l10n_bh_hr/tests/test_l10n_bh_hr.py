import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


async def _weekday_schedule():
    WS = get_model("WorkSchedule")
    WSL = get_model("WorkScheduleLine")
    sched = await WS.create(name=f"Std {uuid.uuid4().hex[:4]}")
    for day in ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday"]:
        await WSL.create(schedule=sched.id, day_of_week=day, start_time=8.0, end_time=16.0)
    return sched


class TestBahrainLeave(TestCase):
    async def test_seeded_plan_and_type(self):
        plan = await get_model("AccrualPlan").filter(name="Bahrain Annual Leave").first()
        self.assertIsNotNone(plan)
        await plan.fetch_related("levels")
        self.assertEqual(len(plan.levels), 1)  # 2.5/month from joining
        # Resolve by stable seed identifier, not display name: other localizations
        # (l10n_ae_hr, l10n_sa_hr) seed their own "Annual Leave", so name is not unique.
        ltype = await get_model("LeaveType").filter(identifier="l10n_bh_leave_annual").first()
        await ltype.fetch_related("accrual_plan")
        self.assertEqual(ltype.accrual_plan.id, plan.id)

    async def test_full_year_totals_thirty(self):
        sched = await _weekday_schedule()
        emp = await get_model("Employee").create(
            name=f"E {uuid.uuid4().hex[:4]}", work_schedule=sched.id, hire_date=date(2024, 1, 1)
        )
        plan = await get_model("AccrualPlan").filter(name="Bahrain Annual Leave").first()
        earned = await plan.earned_to_date(emp, as_of=date(2025, 1, 1))
        self.assertTrue(29.0 <= earned <= 31.0, earned)
