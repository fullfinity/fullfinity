# SPDX-License-Identifier: Apache-2.0
import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestUAELeave(TestCase):
    async def test_seeded_plan_and_type(self):
        plan = await get_model("AccrualPlan").filter(name="UAE Annual Accrual").first()
        self.assertIsNotNone(plan)
        await plan.fetch_related("levels")
        self.assertEqual(len(plan.levels), 2)  # 6–12mo partial + full

        # Resolve by stable seed identifier, not display name: other localizations
        # (e.g. l10n_sa_hr) seed their own "Annual", so name is not unique.
        ltype = await get_model("TimeOffType").filter(identifier="l10n_ae_leave_annual").first()
        self.assertIsNotNone(ltype)
        await ltype.fetch_related("accrual_plan")
        self.assertEqual(ltype.accrual_plan.id, plan.id)

    async def test_statutory_annual_replaces_the_standard_one(self):
        # One Annual leave, not two: the statutory type stands in for the standard Annual
        # hr_timeoff ships, which is archived while nothing has been booked against it.
        TimeOffType = get_model("TimeOffType")
        ltype = await TimeOffType.filter(identifier="l10n_ae_leave_annual").first()
        standard = await TimeOffType.filter(identifier="hr_timeoff_type_annual").include_archived().first()
        self.assertTrue(ltype.accrue_liability)
        self.assertEqual(ltype.replaces_id, standard.id)
        self.assertFalse(standard.active)
        active_generic = await TimeOffType.filter(identifier="hr_timeoff_type_annual").all()
        self.assertEqual(len(active_generic), 0)

    async def test_partial_band_accrual(self):
        WS = get_model("WorkSchedule")
        WSL = get_model("WorkScheduleLine")
        sched = await WS.create(name=f"Std {uuid.uuid4().hex[:4]}")
        for day in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]:
            await WSL.create(schedule=sched.id, day_of_week=day, start_time=8.0, end_time=16.0)
        emp = await get_model("Employee").create(
            name=f"E {uuid.uuid4().hex[:4]}", work_schedule=sched.id, hire_date=date(2024, 1, 1)
        )
        plan = await get_model("AccrualPlan").filter(name="UAE Annual Accrual").first()
        # At exactly 12 months: only the 6–12mo band has accrued (2 days/month × 6 ≈ 12).
        earned = await plan.earned_to_date(emp, as_of=date(2025, 1, 1))
        self.assertTrue(10.0 <= earned <= 14.0, earned)
