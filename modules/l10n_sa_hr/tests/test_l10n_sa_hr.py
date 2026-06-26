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


class TestSaudiLeave(TestCase):
    async def test_seeded_plan_has_two_tiers(self):
        plan = await get_model("AccrualPlan").filter(name="Saudi Annual Leave").first()
        self.assertIsNotNone(plan)
        await plan.fetch_related("levels")
        self.assertEqual(len(plan.levels), 2)  # 21/yr then 30/yr at 5 years
        # Resolve by stable seed identifier, not display name: other localizations
        # (e.g. l10n_ae_hr) seed their own "Annual Leave", so name is not unique.
        ltype = await get_model("LeaveType").filter(identifier="l10n_sa_leave_annual").first()
        await ltype.fetch_related("accrual_plan")
        self.assertEqual(ltype.accrual_plan.id, plan.id)

    async def test_below_five_years_accrues_at_21(self):
        sched = await _weekday_schedule()
        emp = await get_model("Employee").create(
            name=f"E {uuid.uuid4().hex[:4]}", work_schedule=sched.id, hire_date=date(2021, 1, 1)
        )
        plan = await get_model("AccrualPlan").filter(name="Saudi Annual Leave").first()
        # 3 years entirely in the 21/yr tier ≈ 63.
        earned = await plan.earned_to_date(emp, as_of=date(2024, 1, 1))
        self.assertTrue(60.0 <= earned <= 66.0, earned)

    async def test_tier_transition_after_five_years(self):
        sched = await _weekday_schedule()
        emp = await get_model("Employee").create(
            name=f"E {uuid.uuid4().hex[:4]}", work_schedule=sched.id, hire_date=date(2018, 1, 1)
        )
        plan = await get_model("AccrualPlan").filter(name="Saudi Annual Leave").first()
        # 6 years: 5 @ 21 + 1 @ 30 ≈ 135 (proves the tier boundary is crossed).
        earned = await plan.earned_to_date(emp, as_of=date(2024, 1, 1))
        self.assertTrue(131.0 <= earned <= 139.0, earned)
