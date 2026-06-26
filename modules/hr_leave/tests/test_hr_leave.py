import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, FullfinityError
from fullfinity.engine.Q import Q

# 2024-01-01 is a Monday → Mon..Fri = 01-01..01-05, weekend = 01-06/07, Wed = 01-03.
MON = date(2024, 1, 1)
WED = date(2024, 1, 3)
FRI = date(2024, 1, 5)
SUN = date(2024, 1, 7)


class LeaveTestBase(TestCase):
    async def _emp(self, name="Emp", **vals):
        return await get_model("Employee").create(name=f"{name} {uuid.uuid4().hex[:4]}", **vals)

    async def _type(self, name="Annual", **vals):
        return await get_model("LeaveType").create(name=f"{name} {uuid.uuid4().hex[:4]}", **vals)

    async def _weekday_schedule(self):
        """Mon–Fri, 08:00–16:00 (8h/day)."""
        WS = get_model("WorkSchedule")
        WSL = get_model("WorkScheduleLine")
        sched = await WS.create(name=f"Std {uuid.uuid4().hex[:4]}")
        for day in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]:
            await WSL.create(schedule=sched.id, day_of_week=day, start_time=8.0, end_time=16.0)
        return sched

    async def _balance(self, emp, ltype, as_of=None):
        return await ltype.balance_for(emp, as_of=as_of)

    async def _plan(self, method="Calendar Day", cap=0.0, levels=None):
        AP = get_model("AccrualPlan")
        AL = get_model("AccrualLevel")
        plan = await AP.create(name=f"Plan {uuid.uuid4().hex[:4]}", accrual_method=method, cap=cap)
        for lv in levels or [{"start_after_months": 0, "rate": 30, "rate_period": "Year"}]:
            await AL.create(plan=plan.id, **lv)
        return plan

    async def _allocate(self, emp, ltype, qty):
        return await get_model("LeaveLedger").create(
            employee=emp.id, leave_type=ltype.id, quantity=qty, source="Allocation"
        )

    async def _request(self, emp, ltype, d_from, d_to, **vals):
        return await get_model("LeaveRequest").create(
            employee=emp.id, leave_type=ltype.id, date_from=d_from, date_to=d_to, **vals
        )


class TestDuration(LeaveTestBase):
    async def test_working_days_exclude_weekend(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id)
        ltype = await self._type(unit="Day")
        req = await self._request(emp, ltype, MON, SUN)  # Mon..Sun
        self.assertEqual(req.duration, 5.0)  # weekend excluded

    async def test_duration_excludes_company_holiday(self):
        sched = await self._weekday_schedule()
        await get_model("WorkScheduleHoliday").create(
            name="Mid-week closure", schedule=sched.id, date_from=WED, date_to=WED
        )
        emp = await self._emp(work_schedule=sched.id)
        ltype = await self._type(unit="Day")
        req = await self._request(emp, ltype, MON, FRI)  # Mon..Fri minus Wed holiday
        self.assertEqual(req.duration, 4.0)

    async def test_half_day(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id)
        ltype = await self._type(unit="Day")
        req = await self._request(emp, ltype, MON, MON, half_day=True)
        self.assertEqual(req.duration, 0.5)

    async def test_hour_unit(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id)
        ltype = await self._type(unit="Hour")
        req = await self._request(emp, ltype, MON, MON)  # one 8h day
        self.assertEqual(req.duration, 8.0)


class TestWorkflow(LeaveTestBase):
    async def test_approve_posts_ledger_and_reduces_balance(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id)
        ltype = await self._type(unit="Day", allow_negative=False)
        await self._allocate(emp, ltype, 10)
        self.assertEqual(await self._balance(emp, ltype), 10.0)

        LR = get_model("LeaveRequest")
        req = await self._request(emp, ltype, MON, WED)  # 3 working days
        self.assertEqual(req.duration, 3.0)
        inst = await LR.filter(id=req.id).first()
        await LR.action_submit([inst])
        self.assertEqual((await LR.filter(id=req.id).first()).state, "To Approve")
        await LR.action_approve([await LR.filter(id=req.id).first()])
        self.assertEqual((await LR.filter(id=req.id).first()).state, "Approved")
        self.assertEqual(await self._balance(emp, ltype), 7.0)

    async def test_refuse_restores_balance(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id)
        ltype = await self._type(unit="Day", allow_negative=True)
        LR = get_model("LeaveRequest")
        req = await self._request(emp, ltype, MON, MON)
        await LR.action_approve([await LR.filter(id=req.id).first()])
        self.assertEqual(await self._balance(emp, ltype), -1.0)
        await LR.action_refuse([await LR.filter(id=req.id).first()])
        self.assertEqual((await LR.filter(id=req.id).first()).state, "Refused")
        self.assertEqual(await self._balance(emp, ltype), 0.0)

    async def test_insufficient_balance_blocks_approval(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id)
        ltype = await self._type(unit="Day", allow_negative=False)  # zero balance
        LR = get_model("LeaveRequest")
        req = await self._request(emp, ltype, MON, WED)
        with self.assertRaises(FullfinityError):
            await LR.action_approve([await LR.filter(id=req.id).first()])

    async def test_self_service_auto_approves(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id)
        ltype = await self._type(unit="Day", requires_approval=False, allow_negative=True)
        LR = get_model("LeaveRequest")
        req = await self._request(emp, ltype, MON, MON)
        await LR.action_submit([await LR.filter(id=req.id).first()])
        self.assertEqual((await LR.filter(id=req.id).first()).state, "Approved")


class TestAccrual(LeaveTestBase):
    async def test_calendar_accrual_is_daily_from_joining(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id, hire_date=date(2024, 1, 1))
        plan = await self._plan(method="Calendar Day")  # 30/year
        ltype = await self._type(unit="Day", accrual_plan=plan.id)
        # 30 days in → already accruing, no month-boundary wait.
        bal_1mo = await self._balance(emp, ltype, as_of=date(2024, 1, 31))
        self.assertTrue(2.0 < bal_1mo < 3.0, bal_1mo)
        # Full year ≈ the annual entitlement.
        bal_1yr = await self._balance(emp, ltype, as_of=date(2024, 12, 31))
        self.assertTrue(29.5 <= bal_1yr <= 30.0, bal_1yr)

    async def test_worked_day_proration(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id, hire_date=date(2024, 1, 1))
        plan = await self._plan(method="Worked Day")  # 30/year over ~260 working days
        # 4 working weeks = 20 working days → 20 * (30/260) ≈ 2.31.
        earned = await plan.earned_to_date(emp, as_of=date(2024, 1, 29))
        self.assertAlmostEqual(earned, 20 * (30 / 260), places=2)

    async def test_bahrain_full_year_totals_thirty(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id, hire_date=date(2024, 1, 1))
        plan = await self._plan(
            method="Worked Day",
            levels=[{"start_after_months": 0, "rate": 2.5, "rate_period": "Month"}],
        )  # 2.5/month = 30/year
        earned = await plan.earned_to_date(emp, as_of=date(2025, 1, 1))
        self.assertTrue(29.0 <= earned <= 31.0, earned)

    async def test_tenure_tiers_saudi(self):
        emp = await self._emp(hire_date=date(2018, 1, 1))  # calendar method needs no schedule
        plan = await self._plan(
            method="Calendar Day",
            levels=[
                {"start_after_months": 0, "rate": 21, "rate_period": "Year"},
                {"start_after_months": 60, "rate": 30, "rate_period": "Year"},
            ],
        )
        # 6 years: 5 @ 21/yr + 1 @ 30/yr ≈ 135.
        earned = await plan.earned_to_date(emp, as_of=date(2024, 1, 1))
        self.assertTrue(133.0 <= earned <= 137.0, earned)

    async def test_eligibility_delays_accrual(self):
        emp = await self._emp(hire_date=date(2024, 1, 1))
        plan = await self._plan(
            method="Calendar Day",
            levels=[{"start_after_months": 6, "rate": 30, "rate_period": "Year"}],
        )
        self.assertEqual(await plan.earned_to_date(emp, as_of=date(2024, 4, 1)), 0.0)
        self.assertTrue(await plan.earned_to_date(emp, as_of=date(2024, 9, 1)) > 0.0)

    async def test_cap(self):
        emp = await self._emp(hire_date=date(2020, 1, 1))
        plan = await self._plan(method="Calendar Day", cap=10.0)  # 30/yr, 4 yrs → capped
        earned = await plan.earned_to_date(emp, as_of=date(2024, 1, 1))
        self.assertEqual(earned, 10.0)

    async def test_balance_is_earned_minus_consumed(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id, hire_date=date(2023, 1, 1))
        plan = await self._plan(method="Calendar Day")
        ltype = await self._type(unit="Day", accrual_plan=plan.id, allow_negative=True)
        as_of = date(2024, 2, 9)
        before = await self._balance(emp, ltype, as_of=as_of)
        LR = get_model("LeaveRequest")
        # 2024-02-05..02-09 = Mon..Fri = 5 working days.
        req = await self._request(emp, ltype, date(2024, 2, 5), date(2024, 2, 9))
        self.assertEqual(req.duration, 5.0)
        await LR.action_approve([await LR.filter(id=req.id).first()])
        after = await self._balance(emp, ltype, as_of=as_of)
        # earned(as_of) is identical before/after; only consumption changed.
        self.assertAlmostEqual(after, round(before - 5.0, 2), places=2)


class TestApprovalAuthorization(LeaveTestBase):
    async def test_only_line_manager_or_hr_can_approve(self):
        User = get_model("User")
        LR = get_model("LeaveRequest")
        boss_user = await User.create(name="Boss", email=f"boss-{uuid.uuid4().hex[:6]}@x.com")
        other_user = await User.create(name="Other", email=f"other-{uuid.uuid4().hex[:6]}@x.com")
        boss = await self._emp("Boss", user=boss_user.id)
        emp = await self._emp("Report", manager=boss.id)
        ltype = await self._type(unit="Day", allow_negative=True)
        req = await self._request(emp, ltype, MON, MON)
        await LR.action_submit([await LR.filter(id=req.id).first()])

        # An unrelated employee (not the manager, not HR) cannot approve.
        self.act_as(other_user)
        with self.assertRaises(FullfinityError):
            await LR.action_approve([await LR.filter(id=req.id).first()])
        self.assertEqual((await LR.filter(id=req.id).first()).state, "To Approve")

        # The employee's own line manager can.
        self.act_as(boss_user)
        await LR.action_approve([await LR.filter(id=req.id).first()])
        self.assertEqual((await LR.filter(id=req.id).first()).state, "Approved")

    async def test_owner_can_withdraw_unrelated_cannot(self):
        User = get_model("User")
        LR = get_model("LeaveRequest")
        emp_user = await User.create(name="Self", email=f"self-{uuid.uuid4().hex[:6]}@x.com")
        other_user = await User.create(name="Nosy", email=f"nosy-{uuid.uuid4().hex[:6]}@x.com")
        emp = await self._emp("Self", user=emp_user.id)
        ltype = await self._type(unit="Day", allow_negative=True)
        req = await self._request(emp, ltype, MON, MON)
        await LR.action_submit([await LR.filter(id=req.id).first()])

        # An unrelated user can't refuse someone else's request.
        self.act_as(other_user)
        with self.assertRaises(FullfinityError):
            await LR.action_refuse([await LR.filter(id=req.id).first()])
        # The employee can withdraw (refuse) their own.
        self.act_as(emp_user)
        await LR.action_refuse([await LR.filter(id=req.id).first()])
        self.assertEqual((await LR.filter(id=req.id).first()).state, "Refused")


class TestRecordRuleScoping(LeaveTestBase):
    async def test_rule_q_paths_scope_correctly(self):
        """The record-rule Q paths (own + direct-reports) resolve against the schema
        and scope as intended. (Enforcement itself runs in the non-elevated request
        path; here we validate the expressions used by the rules.)"""
        User = get_model("User")
        LR = get_model("LeaveRequest")
        boss_user = await User.create(name="Boss", email=f"b-{uuid.uuid4().hex[:6]}@x.com")
        emp_user = await User.create(name="Emp", email=f"e-{uuid.uuid4().hex[:6]}@x.com")
        boss = await self._emp("Boss", user=boss_user.id)
        emp = await self._emp("Report", user=emp_user.id, manager=boss.id)
        outsider = await self._emp("Outsider")
        ltype = await self._type(unit="Day", allow_negative=True)
        mine = await self._request(emp, ltype, MON, MON)
        theirs = await self._request(outsider, ltype, MON, MON)

        # Own: the employee sees their own request, not the outsider's.
        own = await LR.filter(Q(employee__user__id__eq=emp_user.id)).all()
        own_ids = {r.id for r in own}
        self.assertIn(mine.id, own_ids)
        self.assertNotIn(theirs.id, own_ids)

        # Direct reports: the boss sees the report's request via the manager path.
        team = await LR.filter(Q(employee__manager__user__id__eq=boss_user.id)).all()
        team_ids = {r.id for r in team}
        self.assertIn(mine.id, team_ids)
        self.assertNotIn(theirs.id, team_ids)
