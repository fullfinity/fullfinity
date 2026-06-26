import uuid
from datetime import datetime, date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, FullfinityError

# 2024-01-01 is a Monday.
MON = date(2024, 1, 1)


class AttendanceBase(TestCase):
    async def _emp(self, **vals):
        return await get_model("Employee").create(name=f"E {uuid.uuid4().hex[:4]}", **vals)

    async def _weekday_schedule(self):
        WS = get_model("WorkSchedule")
        WSL = get_model("WorkScheduleLine")
        sched = await WS.create(name=f"Std {uuid.uuid4().hex[:4]}")
        for day in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]:
            await WSL.create(schedule=sched.id, day_of_week=day, start_time=8.0, end_time=16.0)
        return sched

    async def _attendance(self, emp, ci, co=None):
        return await get_model("Attendance").create(employee=emp.id, check_in=ci, check_out=co)


class TestAttendance(AttendanceBase):
    async def test_open_attendance_has_no_worked_hours(self):
        emp = await self._emp()
        att = await self._attendance(emp, datetime(2024, 1, 1, 8, 0))
        self.assertIsNone(att.check_out)
        self.assertEqual(att.worked_hours, 0.0)

    async def test_double_check_in_blocked(self):
        emp = await self._emp()
        await self._attendance(emp, datetime(2024, 1, 1, 8, 0))
        with self.assertRaises(FullfinityError):
            await self._attendance(emp, datetime(2024, 1, 1, 9, 0))

    async def test_worked_hours(self):
        emp = await self._emp()
        att = await self._attendance(emp, datetime(2024, 1, 1, 8, 0), datetime(2024, 1, 1, 16, 30))
        self.assertEqual(att.worked_hours, 8.5)

    async def test_overtime_beyond_schedule(self):
        sched = await self._weekday_schedule()  # Mon–Fri, 8h/day
        emp = await self._emp(work_schedule=sched.id)
        # Worked 10h on a Monday → 2h overtime over the 8h schedule.
        att = await self._attendance(emp, datetime(2024, 1, 1, 8, 0), datetime(2024, 1, 1, 18, 0))
        self.assertEqual(att.worked_hours, 10.0)
        self.assertEqual(att.overtime_hours, 2.0)

    async def test_holiday_work_is_all_overtime(self):
        sched = await self._weekday_schedule()
        await get_model("WorkScheduleHoliday").create(
            name="Closure", schedule=sched.id, date_from=MON, date_to=MON
        )
        emp = await self._emp(work_schedule=sched.id)
        # Expected hours on the holiday = 0, so all 5 worked hours are overtime.
        att = await self._attendance(emp, datetime(2024, 1, 1, 8, 0), datetime(2024, 1, 1, 13, 0))
        self.assertEqual(att.overtime_hours, 5.0)

    async def test_check_out_action_closes_record(self):
        emp = await self._emp()
        att = await self._attendance(emp, datetime(2024, 1, 1, 8, 0))
        Attendance = get_model("Attendance")
        await Attendance.action_check_out([await Attendance.filter(id=att.id).first()])
        fresh = await Attendance.filter(id=att.id).first()
        self.assertIsNotNone(fresh.check_out)


class TestPunch(AttendanceBase):
    async def test_punch_toggles_in_then_out(self):
        emp = await self._emp()
        Attendance = get_model("Attendance")
        att, action = await Attendance.punch(emp)
        self.assertEqual(action, "check_in")
        self.assertIsNone((await Attendance.filter(id=att.id).first()).check_out)
        _, action2 = await Attendance.punch(emp)
        self.assertEqual(action2, "check_out")
        self.assertIsNotNone((await Attendance.filter(id=att.id).first()).check_out)

    async def test_punch_recovers_from_forgotten_checkout(self):
        emp = await self._emp()
        Attendance = get_model("Attendance")
        # A stale open record from long ago (someone forgot to check out).
        stale = await self._attendance(emp, datetime(2024, 1, 1, 8, 0))
        att, action = await Attendance.punch(emp)
        # Punch opens a fresh check-in (does not just close the stale at 'now').
        self.assertEqual(action, "check_in")
        self.assertIsNone((await Attendance.filter(id=att.id).first()).check_out)
        # The stale record was capped at the max shift (16h), not left open.
        closed_stale = await Attendance.filter(id=stale.id).first()
        self.assertIsNotNone(closed_stale.check_out)
        self.assertEqual(closed_stale.worked_hours, 16.0)


class TestOvertimeAutoDraft(AttendanceBase):
    async def _default_category(self, company_id, multiplier=1.5):
        return await get_model("OvertimeCategory").create(
            name=f"Normal {uuid.uuid4().hex[:4]}", multiplier=multiplier,
            is_default=True, company=company_id,
        )

    async def test_checkout_drafts_overtime(self):
        sched = await self._weekday_schedule()  # Mon–Fri 8h
        emp = await self._emp(work_schedule=sched.id)
        # 10h on a Monday → 2h overtime over the 8h schedule.
        att = await self._attendance(emp, datetime(2024, 1, 1, 8, 0), datetime(2024, 1, 1, 18, 0))
        await self._default_category(att.company_id)

        draft = await get_model("Overtime").draft_from_attendance(await get_model("Attendance").filter(id=att.id).first())
        self.assertIsNotNone(draft)
        self.assertEqual(draft.state, "Draft")          # never auto-approved
        self.assertEqual(draft.source, "Attendance")
        self.assertEqual(draft.hours, 2.0)
        self.assertEqual(draft.attendance_id, att.id)
        await draft.fetch_related("category")
        self.assertIsNotNone(draft.category)             # default category assigned

    async def test_no_overtime_no_draft(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id)
        # Exactly the 8h schedule → no overtime → no draft.
        att = await self._attendance(emp, datetime(2024, 1, 1, 8, 0), datetime(2024, 1, 1, 16, 0))
        await self._default_category(att.company_id)
        draft = await get_model("Overtime").draft_from_attendance(await get_model("Attendance").filter(id=att.id).first())
        self.assertIsNone(draft)

    async def test_draft_is_idempotent(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id)
        att = await self._attendance(emp, datetime(2024, 1, 1, 8, 0), datetime(2024, 1, 1, 18, 0))
        await self._default_category(att.company_id)
        Overtime = get_model("Overtime")
        fresh = await get_model("Attendance").filter(id=att.id).first()
        await Overtime.draft_from_attendance(fresh)
        await Overtime.draft_from_attendance(fresh)  # second call must not duplicate
        claims = await Overtime.filter(attendance=att.id).all()
        self.assertEqual(len(claims), 1)


class TestOvertimeWorkflow(AttendanceBase):
    async def test_submit_requires_category(self):
        emp = await self._emp()
        Overtime = get_model("Overtime")
        ot = await Overtime.create(employee=emp.id, date=MON, hours=3.0)
        with self.assertRaises(FullfinityError):
            await Overtime.action_submit([await Overtime.filter(id=ot.id).first()])

    async def test_submit_then_approve(self):
        emp = await self._emp()
        cat = await get_model("OvertimeCategory").create(name=f"WE {uuid.uuid4().hex[:4]}", multiplier=1.5)
        Overtime = get_model("Overtime")
        ot = await Overtime.create(employee=emp.id, date=MON, hours=3.0, category=cat.id)
        await Overtime.action_submit([await Overtime.filter(id=ot.id).first()])
        self.assertEqual((await Overtime.filter(id=ot.id).first()).state, "To Approve")
        await Overtime.action_approve([await Overtime.filter(id=ot.id).first()])
        self.assertEqual((await Overtime.filter(id=ot.id).first()).state, "Approved")

    async def test_manager_computed_from_employee(self):
        boss = await self._emp()
        emp = await self._emp(manager=boss.id)
        Overtime = get_model("Overtime")
        cat = await get_model("OvertimeCategory").create(name=f"N {uuid.uuid4().hex[:4]}", multiplier=1.25)
        ot = await Overtime.create(employee=emp.id, date=MON, hours=2.0, category=cat.id)
        fresh = await Overtime.filter(id=ot.id).first()
        self.assertEqual(fresh.manager_id, boss.id)
