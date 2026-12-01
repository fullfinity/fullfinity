# SPDX-License-Identifier: Apache-2.0
import uuid
from contextlib import asynccontextmanager
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, FullfinityError, AccessError
from fullfinity.engine.context import elevate_ctx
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
        return await get_model("TimeOffType").create(name=f"{name} {uuid.uuid4().hex[:4]}", **vals)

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
        return await get_model("TimeOffLedger").create(
            employee=emp.id, time_off_type=ltype.id, quantity=qty, source="Allocation"
        )

    async def _request(self, emp, ltype, d_from, d_to, **vals):
        return await get_model("TimeOffRequest").create(
            employee=emp.id, time_off_type=ltype.id, date_from=d_from, date_to=d_to, **vals
        )


class TestDisplayName(LeaveTestBase):
    async def test_request_display_name_is_employee_and_type(self):
        emp = await self._emp("Amina")
        ltype = await self._type("Annual")
        req = await self._request(emp, ltype, MON, MON, half_day=True)
        await req.get_display_name()
        self.assertEqual(req.display_name, f"{emp.name} - {ltype.name}")

    async def test_allocation_display_name_is_employee_and_type(self):
        emp = await self._emp("Yusuf")
        ltype = await self._type("Sick")
        entry = await self._allocate(emp, ltype, 5)
        await entry.get_display_name()
        self.assertEqual(entry.display_name, f"{emp.name} - {ltype.name}")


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

        LR = get_model("TimeOffRequest")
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
        LR = get_model("TimeOffRequest")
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
        LR = get_model("TimeOffRequest")
        req = await self._request(emp, ltype, MON, WED)
        with self.assertRaises(FullfinityError):
            await LR.action_approve([await LR.filter(id=req.id).first()])

    async def test_self_service_auto_approves(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id)
        ltype = await self._type(unit="Day", requires_approval=False, allow_negative=True)
        LR = get_model("TimeOffRequest")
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
        LR = get_model("TimeOffRequest")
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
        LR = get_model("TimeOffRequest")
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
        LR = get_model("TimeOffRequest")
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


class TestApproverFreeze(LeaveTestBase):
    """`manager` (the Approver) tracks the employee's live line manager while the
    request is open, but is frozen as the approver-of-record once decided — a later
    org-chart change (which re-runs compute_manager via the cross-model dependency
    cascade on employee.manager) must not rewrite history."""

    async def test_approved_request_keeps_original_approver_when_manager_changes(self):
        LR = get_model("TimeOffRequest")
        boss1 = await self._emp("Boss One")
        boss2 = await self._emp("Boss Two")
        emp = await self._emp("Report", manager=boss1.id)
        ltype = await self._type(unit="Day", allow_negative=True)

        req = await self._request(emp, ltype, MON, MON)
        self.assertEqual((await LR.filter(id=req.id).first()).manager_id, boss1.id)
        await LR.action_approve([await LR.filter(id=req.id).first()])

        # Re-org: the employee now reports to a different manager.
        await emp.update(manager=boss2.id)

        # The approved request still records the manager it was routed to/decided by.
        self.assertEqual((await LR.filter(id=req.id).first()).manager_id, boss1.id)

    async def test_open_request_tracks_the_current_manager(self):
        LR = get_model("TimeOffRequest")
        boss1 = await self._emp("Boss One")
        boss2 = await self._emp("Boss Two")
        emp = await self._emp("Report", manager=boss1.id)
        ltype = await self._type(unit="Day", allow_negative=True)

        req = await self._request(emp, ltype, MON, MON)  # Draft
        self.assertEqual((await LR.filter(id=req.id).first()).manager_id, boss1.id)

        # While still open, a manager change re-points the approver.
        await emp.update(manager=boss2.id)
        self.assertEqual((await LR.filter(id=req.id).first()).manager_id, boss2.id)


class TestTwoLevelApproval(LeaveTestBase):
    """A leave type with `requires_hr_approval` routes Manager → HR: To Approve
    (manager) → HR Approval → Approved. The ledger posts only at the final grant, and
    the second step is HR-only (the line manager can't self-serve it)."""

    async def _hr_user_with_employee(self, name="HR"):
        User = get_model("User")
        Group = get_model("Group")
        user = await User.create(
            name=name, email=f"hr-{uuid.uuid4().hex[:6]}@x.com", state="Activated"
        )
        group = await Group.filter(identifier__eq="hr_manager").first()
        await user.update(groups=[["link", group.id]])
        # Make the group visible to get_current_user_group_identifiers under act_as().
        await type(self).env.build_caches(only_user_registry=True)
        emp = await self._emp("HR Officer", user=user.id)
        return await User.filter(id=user.id).first(), emp

    async def _two_level_type(self):
        return await self._type(
            unit="Day", allow_negative=True,
            requires_approval=True, requires_hr_approval=True,
        )

    async def test_manager_then_hr_two_step(self):
        User = get_model("User")
        LR = get_model("TimeOffRequest")
        boss_user = await User.create(name="Boss", email=f"boss-{uuid.uuid4().hex[:6]}@x.com")
        boss = await self._emp("Boss", user=boss_user.id)
        emp = await self._emp("Report", manager=boss.id)
        hr_user, hr_emp = await self._hr_user_with_employee()
        ltype = await self._two_level_type()

        req = await self._request(emp, ltype, MON, MON)
        await LR.action_submit([await LR.filter(id=req.id).first()])
        self.assertEqual((await LR.filter(id=req.id).first()).state, "To Approve")

        # Manager approves → parks at HR Approval; nothing consumed yet.
        self.act_as(boss_user)
        await LR.action_approve([await LR.filter(id=req.id).first()])
        self.assertEqual((await LR.filter(id=req.id).first()).state, "HR Approval")
        self.assertEqual(await self._balance(emp, ltype), 0.0)

        # The line manager cannot grant the HR step.
        with self.assertRaises(FullfinityError):
            await LR.action_approve([await LR.filter(id=req.id).first()])
        self.assertEqual((await LR.filter(id=req.id).first()).state, "HR Approval")

        # HR grants the second approval → Approved, ledger posted, HR approver stamped.
        self.act_as(hr_user)
        await LR.action_approve([await LR.filter(id=req.id).first()])
        done = await LR.filter(id=req.id).first()
        self.assertEqual(done.state, "Approved")
        self.assertEqual(await self._balance(emp, ltype), -1.0)
        self.assertEqual(done.hr_approver_id, hr_emp.id)

    async def test_single_level_type_skips_hr_step(self):
        # requires_hr_approval defaults False → To Approve straight to Approved.
        LR = get_model("TimeOffRequest")
        ltype = await self._type(unit="Day", allow_negative=True, requires_approval=True)
        emp = await self._emp("Solo")
        req = await self._request(emp, ltype, MON, MON)
        await LR.action_submit([await LR.filter(id=req.id).first()])
        self.assertEqual((await LR.filter(id=req.id).first()).state, "To Approve")
        await LR.action_approve([await LR.filter(id=req.id).first()])
        self.assertEqual((await LR.filter(id=req.id).first()).state, "Approved")

    async def test_hr_type_requires_manager_first(self):
        # A leave type can't require HR approval without manager approval.
        with self.assertRaises(FullfinityError):
            await self._type(requires_approval=False, requires_hr_approval=True)


class TestRecordRuleScoping(LeaveTestBase):
    async def test_rule_q_paths_scope_correctly(self):
        """The record-rule Q paths (own + direct-reports) resolve against the schema
        and scope as intended. (Enforcement itself runs in the non-elevated request
        path; here we validate the expressions used by the rules.)"""
        User = get_model("User")
        LR = get_model("TimeOffRequest")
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


class TestDefaultEmployee(LeaveTestBase):
    """The applicant defaults to the current user's own employee (self-service)."""

    async def test_employee_defaults_to_current_users_employee(self):
        User = get_model("User")
        user = await User.create(name="Applicant", email=f"app-{uuid.uuid4().hex[:6]}@x.com")
        emp = await self._emp("Applicant", user=user.id)
        ltype = await self._type("Annual")

        self.act_as(user)  # env.user drives the default
        req = await get_model("TimeOffRequest").create(
            time_off_type=ltype.id, date_from=MON, date_to=MON
        )
        await req.fetch_related("employee")
        self.assertEqual(req.employee.id, emp.id)

    async def test_explicit_employee_overrides_the_default(self):
        # A manager filing on someone's behalf: the passed employee wins over the default.
        User = get_model("User")
        user = await User.create(name="Mgr", email=f"mgr-{uuid.uuid4().hex[:6]}@x.com")
        await self._emp("Mgr", user=user.id)
        target = await self._emp("Target")
        ltype = await self._type("Annual")

        self.act_as(user)
        req = await self._request(target, ltype, MON, MON)
        await req.fetch_related("employee")
        self.assertEqual(req.employee.id, target.id)


class TestLeaveCreateEnforcement(LeaveTestBase):
    """Record-rule enforcement of who a request may be FILED for, run de-elevated
    (ACL + record rules ON) exactly as the request path runs it."""

    async def _user_in(self, group_identifier, name, email):
        User = get_model("User")
        Group = get_model("Group")
        Company = get_model("Company")
        company = await Company.filter().first()
        user = await User.create(
            name=name, email=email, state="Activated", default_company=company
        )
        group = await Group.filter(identifier__eq=group_identifier).first()
        await user.update(groups=[["link", group.id]])
        return user

    @asynccontextmanager
    async def _as(self, user):
        env = type(self).env
        ou, oid, ocids = env._user, env.user_id, env.active_company_ids
        env.user = user
        cid = env.default_company_id
        env.active_company_ids = [cid] if cid else []
        await env.build_caches(only_user_registry=True)
        token = elevate_ctx.set(False)
        try:
            yield
        finally:
            elevate_ctx.reset(token)
            env._user, env.user_id, env.active_company_ids = ou, oid, ocids

    async def test_employee_cannot_file_for_an_unrelated_colleague(self):
        LR = get_model("TimeOffRequest")
        user = await self._user_in("hr_user", "Emp", f"emp-{uuid.uuid4().hex[:6]}@x.com")
        mine = await self._emp("Emp", user=user.id)
        stranger = await self._emp("Stranger")
        ltype = await self._type(unit="Day", allow_negative=True)

        async with self._as(user):
            # Filing for themselves is allowed.
            own = await LR.create(
                employee=mine.id, time_off_type=ltype.id, date_from=MON, date_to=MON
            )
            self.assertTrue(own.id)
            # Filing for someone who is neither them nor their report is blocked.
            with self.assertRaises(AccessError):
                await LR.create(
                    employee=stranger.id, time_off_type=ltype.id, date_from=MON, date_to=MON
                )

    async def test_manager_may_file_for_a_direct_report(self):
        LR = get_model("TimeOffRequest")
        boss_user = await self._user_in("hr_user", "Boss", f"boss-{uuid.uuid4().hex[:6]}@x.com")
        boss = await self._emp("Boss", user=boss_user.id)
        report = await self._emp("Report", manager=boss.id)
        ltype = await self._type(unit="Day", allow_negative=True)

        async with self._as(boss_user):
            req = await LR.create(
                employee=report.id, time_off_type=ltype.id, date_from=MON, date_to=MON
            )
            self.assertTrue(req.id)

    async def test_manager_may_file_for_an_indirect_report(self):
        # A skip-level manager can file for a report-of-a-report (whole subtree).
        LR = get_model("TimeOffRequest")
        boss_user = await self._user_in("hr_user", "Boss", f"boss2-{uuid.uuid4().hex[:6]}@x.com")
        boss = await self._emp("Boss", user=boss_user.id)
        mid = await self._emp("Mid", manager=boss.id)
        report = await self._emp("Deep Report", manager=mid.id)
        ltype = await self._type(unit="Day", allow_negative=True)

        async with self._as(boss_user):
            req = await LR.create(
                employee=report.id, time_off_type=ltype.id, date_from=MON, date_to=MON
            )
            self.assertTrue(req.id)


class TestResetToDraft(LeaveTestBase):
    """Reset to Draft must be reachable from EVERY non-Draft state.

    The button is the only way back, and a `visible:` rule that omits a state is
    silent — nothing raises, the record simply has no way out. It shipped omitting
    'To Approve' and 'HR Approval', so a request submitted by mistake could only go
    forward: the requester could not withdraw it and the approver could not hand it
    back. These pin the button's states against the view AND that the method really
    returns each state to Draft.
    """

    def _reset_states(self):
        """The states the form's Reset to Draft button declares itself visible in."""
        import yaml
        arch = yaml.safe_load(
            open("fullfinity/modules/hr_timeoff/views/time_off_request_views.yaml")
        )
        form = next(r for r in arch if r.get("identifier") == "time_off_request_form_view")
        btn = next(n for n in form["arch"]
                   if n["type"] == "actionButton"
                   and n["properties"]["method"] == "action_reset_to_draft")
        return btn["properties"]["visible"]

    async def test_reset_from_submitted_withdraws_the_request(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id)
        ltype = await self._type(unit="Day", allow_negative=True)
        LR = get_model("TimeOffRequest")
        req = await self._request(emp, ltype, MON, MON)
        await LR.action_submit([await LR.filter(id=req.id).first()])
        self.assertEqual((await LR.filter(id=req.id).first()).state, "To Approve")
        await LR.action_reset_to_draft([await LR.filter(id=req.id).first()])
        self.assertEqual((await LR.filter(id=req.id).first()).state, "Draft")

    async def test_reset_from_hr_approval_clears_the_second_level_stamp(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id)
        ltype = await self._type(unit="Day", allow_negative=True,
                                 requires_approval=True, requires_hr_approval=True)
        LR = get_model("TimeOffRequest")
        req = await self._request(emp, ltype, MON, MON)
        await LR.action_submit([await LR.filter(id=req.id).first()])
        await LR.action_approve([await LR.filter(id=req.id).first()])
        self.assertEqual((await LR.filter(id=req.id).first()).state, "HR Approval")
        await LR.action_reset_to_draft([await LR.filter(id=req.id).first()])
        back = await LR.filter(id=req.id).first()
        self.assertEqual(back.state, "Draft")
        self.assertIsNone(back.hr_approver_id, "a reopened request must re-earn HR sign-off")

    async def test_reset_from_approved_restores_the_balance(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id)
        ltype = await self._type(unit="Day", allow_negative=True)
        await self._allocate(emp, ltype, 10)
        LR = get_model("TimeOffRequest")
        req = await self._request(emp, ltype, MON, WED)  # 3 working days
        await LR.action_approve([await LR.filter(id=req.id).first()])
        self.assertEqual(await self._balance(emp, ltype), 7.0)
        await LR.action_reset_to_draft([await LR.filter(id=req.id).first()])
        self.assertEqual((await LR.filter(id=req.id).first()).state, "Draft")
        self.assertEqual(await self._balance(emp, ltype), 10.0)


class TestSubmittedRequestFreeze(LeaveTestBase):
    """A request is frozen the moment it is SUBMITTED, not only once approved.

    While it sits in To Approve the approver is being asked to sign off on a specific
    employee/type/date range; if the requester can still edit it, the approval lands on
    something nobody reviewed — silently, because nothing raises. `To Approve` was
    missing from the freeze condition, so a submitted request stayed fully editable.

    The freeze is bypassed under `elevate()`, and every test method runs inside the
    harness's ambient `elevate()`; `_frozen` turns it off around the write so the check
    actually fires (as it does for a real, non-elevated API call), and asserts on the
    controlled-edits message so a stray ACL/lookup error can't pass for the wrong reason.
    """

    async def _submitted(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id)
        ltype = await self._type(unit="Day", allow_negative=True)
        LR = get_model("TimeOffRequest")
        req = await self._request(emp, ltype, MON, WED)
        await LR.action_submit([await LR.filter(id=req.id).first()])
        return await LR.filter(id=req.id).first()

    async def _frozen(self, make_coro):
        async with self.act_as_role("hr_manager"):
            raised = None
            try:
                await make_coro()
            except FullfinityError as e:
                raised = e
        self.assertIsNotNone(raised, "expected the frozen record to reject the edit")
        self.assertIn("cannot be modified", str(raised))

    async def test_submitted_request_rejects_a_date_change(self):
        req = await self._submitted()
        self.assertEqual(req.state, "To Approve")
        await self._frozen(lambda: req.update(date_to=FRI))

    async def test_submitted_request_rejects_a_type_change(self):
        req = await self._submitted()
        other = await self._type("Sick")
        await self._frozen(lambda: req.update(time_off_type=other.id))

    async def test_draft_request_is_still_editable(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id)
        ltype = await self._type(unit="Day", allow_negative=True)
        LR = get_model("TimeOffRequest")
        req = await self._request(emp, ltype, MON, MON)
        async with self.act_as_role("hr_manager"):
            await req.update(date_to=WED)
        self.assertEqual((await LR.filter(id=req.id).first()).date_to, WED)

    async def test_withdraw_then_edit_then_resubmit(self):
        """The escape hatch the freeze depends on: reset to Draft reopens for editing."""
        LR = get_model("TimeOffRequest")
        req = await self._submitted()
        await LR.action_reset_to_draft([req])
        reopened = await LR.filter(id=req.id).first()
        self.assertEqual(reopened.state, "Draft")
        async with self.act_as_role("hr_manager"):
            await reopened.update(date_to=FRI)
        await LR.action_submit([await LR.filter(id=req.id).first()])
        after = await LR.filter(id=req.id).first()
        self.assertEqual(after.state, "To Approve")
        self.assertEqual(after.date_to, FRI)

class TestEmployeeFacetIsFlat(LeaveTestBase):
    """The Employee browse facet must list PEOPLE, not an org chart.

    The drill-down used to switch itself on for any facet whose related model declared
    `_parent_field`. Employee declares one (`manager`) for the org chart, so this facet
    silently rendered as a reporting tree: the employees who actually own the requests
    appeared only after expanding their managers, and each manager's count was the
    roll-up of their whole subtree — the top node read the full total while owning none
    of it. Nothing errored; the facet was just unusable for picking a person.

    The tree is now opt-in per facet (`properties.tree` on the browsepanel). This module's
    employee facet was subsequently removed altogether on cardinality grounds (see
    core's BrowsePanelCardinalityTest); these keep covering the engine default — a tree
    model alone must not produce a drill-down — through that same field.
    """

    async def _one_request(self):
        Employee = get_model("Employee")
        self.assertEqual(Employee._parent_field, "manager",
                         "meaningless unless Employee is still a tree model")
        boss = await self._emp("Facet Boss")
        emp = await self._emp("Facet Report", manager=boss.id)
        ltype = await self._type(unit="Day", allow_negative=True)
        await self._request(emp, ltype, MON, MON)
        return boss, emp

    async def test_facet_lists_the_requester_not_their_manager(self):
        from fullfinity.engine.api.api import FilterPanelPayload, compute_filter_panel_values
        boss, emp = await self._one_request()
        data = await compute_filter_panel_values(
            "TimeOffRequest", FilterPanelPayload(fields=["employee"]))
        values = data["employee"]["values"]
        ids = {v.get("id") for v in values}
        self.assertIn(emp.id, ids, "the employee who filed the request must be listed directly")
        self.assertNotIn(boss.id, ids, "a manager who filed nothing must not appear")
        self.assertTrue(all("parent" not in v for v in values),
                        f"facet came back tree-shaped without opting in: {values}")

    async def test_opting_in_would_restore_the_drill_down(self):
        """The mechanism still works — this module simply doesn't ask for it."""
        from fullfinity.engine.api.api import FilterPanelPayload, compute_filter_panel_values
        boss, emp = await self._one_request()
        data = await compute_filter_panel_values(
            "TimeOffRequest", FilterPanelPayload(fields=["employee"], tree_fields=["employee"]))
        values = data["employee"]["values"]
        self.assertIn(boss.id, {v.get("id") for v in values},
                      "opting in pulls the ancestor in to connect the tree")


class TestRequestIsCheckedWhenSubmitted(LeaveTestBase):
    """What approval would refuse is refused at SUBMIT, where the employee can fix it — and
    two requests over the same days can never both be granted."""

    async def _submit(self, req):
        LR = get_model("TimeOffRequest")
        await LR.action_submit([await LR.filter(id=req.id).first()])
        return await LR.filter(id=req.id).first()

    async def test_end_before_start_is_refused(self):
        emp = await self._emp()
        ltype = await self._type(allow_negative=True)
        with self.assertRaises(FullfinityError):
            await self._request(emp, ltype, FRI, MON)

    async def test_overlapping_request_cannot_be_submitted(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id)
        ltype = await self._type(allow_negative=True)
        first = await self._submit(await self._request(emp, ltype, MON, WED))
        self.assertEqual(first.state, "To Approve")
        second = await self._request(emp, ltype, WED, FRI)
        with self.assertRaises(FullfinityError):
            await self._submit(second)
        # Nor approved straight from draft by an approver.
        LR = get_model("TimeOffRequest")
        with self.assertRaises(FullfinityError):
            await LR.action_approve([await LR.filter(id=second.id).first()])

    async def test_refused_request_does_not_block_the_same_days(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id)
        ltype = await self._type(allow_negative=True)
        LR = get_model("TimeOffRequest")
        first = await self._submit(await self._request(emp, ltype, MON, WED))
        await LR.action_refuse([first])
        again = await self._submit(await self._request(emp, ltype, MON, WED))
        self.assertEqual(again.state, "To Approve")

    async def test_another_employees_time_off_does_not_clash(self):
        sched = await self._weekday_schedule()
        ltype = await self._type(allow_negative=True)
        await self._submit(await self._request(await self._emp(work_schedule=sched.id), ltype, MON, FRI))
        other = await self._submit(await self._request(await self._emp(work_schedule=sched.id), ltype, MON, FRI))
        self.assertEqual(other.state, "To Approve")

    async def test_insufficient_balance_is_refused_at_submit(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id)
        ltype = await self._type(allow_negative=False)
        await self._allocate(emp, ltype, 2)
        req = await self._request(emp, ltype, MON, WED)  # 3 days, 2 available
        with self.assertRaises(FullfinityError):
            await self._submit(req)
        self.assertEqual((await get_model("TimeOffRequest").filter(id=req.id).first()).state, "Draft")

    async def test_request_with_no_working_time_is_refused(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id)
        ltype = await self._type(allow_negative=True)
        req = await self._request(emp, ltype, date(2024, 1, 6), SUN)  # Sat..Sun
        with self.assertRaises(FullfinityError):
            await self._submit(req)


class TestAvailableBalanceOnTheRequest(LeaveTestBase):
    """The balance is shown where it is asked for — accrued plus allocated, less approved —
    and agrees with the balance approval checks against."""

    async def test_balance_includes_allocations_accrual_and_approved_time(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id, hire_date=date(2023, 1, 1))
        plan = await self._plan(method="Calendar Day")
        ltype = await self._type(accrual_plan=plan.id, allow_negative=True)
        await self._allocate(emp, ltype, 4)
        LR = get_model("TimeOffRequest")
        taken = await self._request(emp, ltype, MON, MON)
        await LR.action_approve([await LR.filter(id=taken.id).first()])

        req = await self._request(emp, ltype, date(2024, 1, 8), date(2024, 1, 8))
        fresh = await LR.filter(id=req.id).first()
        expected = await ltype.balance_for(emp, as_of=date(2024, 1, 8))
        self.assertEqual(fresh.available_balance, expected)
        accrued = await plan.earned_to_date(emp, date(2024, 1, 8))
        self.assertEqual(expected, round(accrued + 4 - 1, 2))

    async def test_a_page_of_requests_gets_each_its_own_balance(self):
        sched = await self._weekday_schedule()
        ltype = await self._type(allow_negative=True)
        rich, poor = await self._emp(work_schedule=sched.id), await self._emp(work_schedule=sched.id)
        await self._allocate(rich, ltype, 10)
        await self._allocate(poor, ltype, 1)
        a = await self._request(rich, ltype, MON, MON)
        b = await self._request(poor, ltype, MON, MON)
        rows = await get_model("TimeOffRequest").filter(id__in=[a.id, b.id]).order_by("id ASC").all()
        self.assertEqual([r.available_balance for r in rows], [10.0, 1.0])


class TestMaximumBalanceCapsTheBalance(LeaveTestBase):
    """"Maximum Balance" stops accrual while the BALANCE is at the cap — it is not a limit on
    lifetime earnings. It used to be: once someone had ever earned the cap they never accrued
    again, however much leave they took."""

    async def _entry(self, emp, ltype, qty, when, source="Request"):
        return await get_model("TimeOffLedger").create(
            employee=emp.id, time_off_type=ltype.id, quantity=qty, source=source, date=when)

    async def test_taking_leave_makes_room_to_accrue_again(self):
        emp = await self._emp(hire_date=date(2020, 1, 1))
        plan = await self._plan(method="Calendar Day", cap=10.0)  # 30/yr — at the cap within months
        ltype = await self._type(accrual_plan=plan.id, allow_negative=True)
        await self._entry(emp, ltype, -10, date(2022, 1, 3))  # spent the full balance
        # Two more years of accrual refill it to the cap (not 0 = lifetime cap − time taken).
        self.assertEqual(await ltype.balance_for(emp, as_of=date(2024, 1, 1)), 10.0)
        # A week after taking it, roughly a week of accrual (30/yr) is back.
        week_later = await ltype.balance_for(emp, as_of=date(2022, 1, 10))
        self.assertAlmostEqual(week_later, round(7 * 30 / 365.25, 2), places=2)

    async def test_accrual_stops_at_the_cap_but_allocations_can_exceed_it(self):
        emp = await self._emp(hire_date=date(2020, 1, 1))
        plan = await self._plan(method="Calendar Day", cap=10.0)
        ltype = await self._type(accrual_plan=plan.id)
        self.assertEqual(await ltype.balance_for(emp, as_of=date(2024, 1, 1)), 10.0)
        await self._entry(emp, ltype, 5, date(2023, 6, 1), source="Allocation")
        self.assertEqual(await ltype.balance_for(emp, as_of=date(2024, 1, 1)), 15.0)

    async def test_uncapped_plan_is_earned_plus_ledger(self):
        emp = await self._emp(hire_date=date(2023, 1, 1))
        plan = await self._plan(method="Calendar Day")
        ltype = await self._type(accrual_plan=plan.id)
        await self._entry(emp, ltype, -3, date(2023, 6, 1))
        earned = await plan.earned_to_date(emp, as_of=date(2024, 1, 1))
        self.assertEqual(await ltype.balance_for(emp, as_of=date(2024, 1, 1)), round(earned - 3, 2))
