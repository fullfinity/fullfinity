# SPDX-License-Identifier: Apache-2.0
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
        await self._default_category(emp.company_id)
        att = await self._attendance(emp, datetime(2024, 1, 1, 8, 0), datetime(2024, 1, 1, 18, 0))

        # Recording the attendance drafts the claim by itself — no button needed.
        draft = await get_model("Overtime").filter(attendance=att.id).first()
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

    async def test_approved_claim_keeps_original_approver_when_manager_changes(self):
        # The approver is the decision-of-record: a later org-chart change must not
        # rewrite who approved a historical overtime claim (via the cross-model
        # employee.manager dependency cascade).
        boss1 = await self._emp()
        boss2 = await self._emp()
        emp = await self._emp(manager=boss1.id)
        cat = await get_model("OvertimeCategory").create(name=f"WE {uuid.uuid4().hex[:4]}", multiplier=1.5)
        Overtime = get_model("Overtime")
        ot = await Overtime.create(employee=emp.id, date=MON, hours=3.0, category=cat.id)
        await Overtime.action_submit([await Overtime.filter(id=ot.id).first()])
        await Overtime.action_approve([await Overtime.filter(id=ot.id).first()])
        self.assertEqual((await Overtime.filter(id=ot.id).first()).manager_id, boss1.id)

        await emp.update(manager=boss2.id)  # re-org after approval
        self.assertEqual((await Overtime.filter(id=ot.id).first()).manager_id, boss1.id)

    async def test_open_claim_tracks_the_current_manager(self):
        boss1 = await self._emp()
        boss2 = await self._emp()
        emp = await self._emp(manager=boss1.id)
        Overtime = get_model("Overtime")
        cat = await get_model("OvertimeCategory").create(name=f"N {uuid.uuid4().hex[:4]}", multiplier=1.25)
        ot = await Overtime.create(employee=emp.id, date=MON, hours=2.0, category=cat.id)  # Draft
        self.assertEqual((await Overtime.filter(id=ot.id).first()).manager_id, boss1.id)

        await emp.update(manager=boss2.id)  # still open → re-points
        self.assertEqual((await Overtime.filter(id=ot.id).first()).manager_id, boss2.id)


class TestAnomaly(AttendanceBase):
    """The advisory red-flag: a record that's internally consistent but wrong.
    Non-stored — must be requested explicitly to hydrate."""

    async def _anomaly(self, att):
        fresh = await get_model("Attendance").filter(id=att.id).first()
        await fresh.hydrate_calculated_fields(only_fields={"anomaly"})
        return fresh.anomaly

    async def test_clean_record_has_no_anomaly(self):
        emp = await self._emp()
        att = await self._attendance(emp, datetime(2024, 1, 1, 8, 0), datetime(2024, 1, 1, 16, 0))
        self.assertIsNone(await self._anomaly(att))

    async def test_open_record_is_not_flagged(self):
        emp = await self._emp()
        att = await self._attendance(emp, datetime(2024, 1, 1, 8, 0))
        self.assertIsNone(await self._anomaly(att))

    async def test_reversed_checkout_flagged(self):
        emp = await self._emp()
        # Check-out before check-in — a closed record, so the open-guard allows it.
        att = await self._attendance(emp, datetime(2024, 1, 1, 16, 0), datetime(2024, 1, 1, 8, 0))
        self.assertEqual(await self._anomaly(att), "Reversed")

    async def test_overlapping_closed_records_both_flagged(self):
        emp = await self._emp()
        # Two closed periods that intersect (09:08–09:25 sits inside 09:00–12:40) —
        # the exact shape seen in the demo/testing data.
        a = await self._attendance(emp, datetime(2024, 1, 1, 9, 0), datetime(2024, 1, 1, 12, 40))
        b = await self._attendance(emp, datetime(2024, 1, 1, 9, 8), datetime(2024, 1, 1, 9, 25))
        self.assertEqual(await self._anomaly(a), "Overlapping")
        self.assertEqual(await self._anomaly(b), "Overlapping")

    async def test_adjacent_records_not_flagged(self):
        emp = await self._emp()
        # Back-to-back but non-overlapping (morning / afternoon) → no false positive.
        a = await self._attendance(emp, datetime(2024, 1, 1, 8, 0), datetime(2024, 1, 1, 12, 0))
        b = await self._attendance(emp, datetime(2024, 1, 1, 13, 0), datetime(2024, 1, 1, 17, 0))
        self.assertIsNone(await self._anomaly(a))
        self.assertIsNone(await self._anomaly(b))

    async def test_open_record_overlapping_closed_is_flagged(self):
        emp = await self._emp()
        # A closed morning shift, then a still-open record that starts inside it.
        # The open record is open-ended, so it overlaps the closed one.
        closed = await self._attendance(emp, datetime(2024, 1, 1, 8, 0), datetime(2024, 1, 1, 16, 0))
        open_att = await self._attendance(emp, datetime(2024, 1, 1, 9, 0))
        self.assertEqual(await self._anomaly(closed), "Overlapping")
        self.assertEqual(await self._anomaly(open_att), "Overlapping")

    async def test_different_employees_never_overlap(self):
        e1 = await self._emp()
        e2 = await self._emp()
        a = await self._attendance(e1, datetime(2024, 1, 1, 9, 0), datetime(2024, 1, 1, 17, 0))
        b = await self._attendance(e2, datetime(2024, 1, 1, 9, 0), datetime(2024, 1, 1, 17, 0))
        self.assertIsNone(await self._anomaly(a))
        self.assertIsNone(await self._anomaly(b))

    # --- punctuality (vs the day's expected window: schedule 08:00–16:00, grace 5m).
    # 2024-01-08 is a plain Monday (avoids the New Year's Day holiday on the 1st). ---
    async def test_late_arrival_flagged(self):
        emp = await self._emp(work_schedule=(await self._weekday_schedule()).id)
        att = await self._attendance(emp, datetime(2024, 1, 8, 8, 30), datetime(2024, 1, 8, 16, 0))
        self.assertEqual(await self._anomaly(att), "Late")

    async def test_early_leave_flagged(self):
        emp = await self._emp(work_schedule=(await self._weekday_schedule()).id)
        att = await self._attendance(emp, datetime(2024, 1, 8, 8, 0), datetime(2024, 1, 8, 15, 0))
        self.assertEqual(await self._anomaly(att), "Early Leave")

    async def test_late_and_early_leave_flagged(self):
        emp = await self._emp(work_schedule=(await self._weekday_schedule()).id)
        att = await self._attendance(emp, datetime(2024, 1, 8, 8, 30), datetime(2024, 1, 8, 15, 0))
        self.assertEqual(await self._anomaly(att), "Late & Early Leave")

    async def test_within_grace_is_clean(self):
        emp = await self._emp(work_schedule=(await self._weekday_schedule()).id)
        # 4 min late in, 4 min early out — inside the 5-minute grace.
        att = await self._attendance(emp, datetime(2024, 1, 8, 8, 4), datetime(2024, 1, 8, 15, 56))
        self.assertIsNone(await self._anomaly(att))

    async def test_no_schedule_no_punctuality(self):
        # No expected window → punctuality can't be judged, so no false Late.
        emp = await self._emp()
        att = await self._attendance(emp, datetime(2024, 1, 8, 11, 0), datetime(2024, 1, 8, 12, 0))
        self.assertIsNone(await self._anomaly(att))

    async def test_grace_setting_widens_tolerance(self):
        CompanyConfig = get_model("CompanyConfig")
        emp = await self._emp(work_schedule=(await self._weekday_schedule()).id)
        # Config is company-scoped and cached across the shared test DB, so restore the
        # default afterwards or the widened grace leaks into sibling tests.
        await CompanyConfig.set_value("hr_attendance_grace_minutes", 45, emp.company_id)
        try:
            att = await self._attendance(emp, datetime(2024, 1, 8, 8, 30), datetime(2024, 1, 8, 16, 0))
            self.assertIsNone(await self._anomaly(att))  # 30 min late < 45 grace
        finally:
            await CompanyConfig.set_value("hr_attendance_grace_minutes", 5, emp.company_id)

    async def test_stored_anomaly_resyncs_prior_record_on_overlap(self):
        """Stored anomaly: a previously-clean record is refreshed to Overlapping when a
        later record lands inside it (the peer resync on create)."""
        emp = await self._emp()
        a = await self._attendance(emp, datetime(2024, 1, 1, 9, 0), datetime(2024, 1, 1, 12, 0))
        self.assertIsNone(await self._anomaly(a))
        await self._attendance(emp, datetime(2024, 1, 1, 10, 0), datetime(2024, 1, 1, 11, 0))
        # `a` was resynced when the overlapping record was created — read the STORED value.
        fresh = await get_model("Attendance").filter(id=a.id).first()
        self.assertEqual(fresh.anomaly, "Overlapping")


class TestOvertimeAgainstTheDay(AttendanceBase):
    """Overtime is the time worked beyond the DAY's schedule: the schedule's own breaks are
    not worked time, and a day split into several attendances is netted as one day."""

    async def _split_schedule(self):
        WS = get_model("WorkSchedule")
        WSL = get_model("WorkScheduleLine")
        sched = await WS.create(name=f"Split {uuid.uuid4().hex[:4]}")
        for day in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]:
            await WSL.create(schedule=sched.id, day_of_week=day, start_time=9.0, end_time=13.0)
            await WSL.create(schedule=sched.id, day_of_week=day, start_time=14.0, end_time=18.0)
        return sched

    async def _category(self, company_id):
        return await get_model("OvertimeCategory").create(
            name=f"Normal {uuid.uuid4().hex[:4]}", multiplier=1.5, is_default=True, company=company_id)

    async def test_lunch_break_is_not_overtime(self):
        emp = await self._emp(work_schedule=(await self._split_schedule()).id)
        # 09:00–18:00 across the 13–14 break is exactly the 8h day — no overtime.
        att = await self._attendance(emp, datetime(2024, 1, 1, 9, 0), datetime(2024, 1, 1, 18, 0))
        self.assertEqual(att.worked_hours, 9.0)
        self.assertEqual(att.overtime_hours, 0.0)
        # Leaving early is never overtime either.
        early = await self._attendance(emp, datetime(2024, 1, 2, 9, 0), datetime(2024, 1, 2, 17, 30))
        self.assertEqual(early.overtime_hours, 0.0)
        late = await self._attendance(emp, datetime(2024, 1, 3, 9, 0), datetime(2024, 1, 3, 19, 0))
        self.assertEqual(late.overtime_hours, 1.0)

    async def test_split_day_is_netted_as_one_day(self):
        emp = await self._emp(work_schedule=(await self._split_schedule()).id)
        Attendance = get_model("Attendance")
        morning = await self._attendance(emp, datetime(2024, 1, 1, 9, 0), datetime(2024, 1, 1, 13, 0))
        afternoon = await self._attendance(emp, datetime(2024, 1, 1, 14, 0), datetime(2024, 1, 1, 19, 30))
        self.assertEqual((await Attendance.filter(id=morning.id).first()).overtime_hours, 0.0)
        self.assertEqual((await Attendance.filter(id=afternoon.id).first()).overtime_hours, 1.5)

    async def test_correcting_an_earlier_record_moves_the_later_ones_overtime(self):
        emp = await self._emp(work_schedule=(await self._split_schedule()).id)
        Attendance = get_model("Attendance")
        morning = await self._attendance(emp, datetime(2024, 1, 1, 9, 0), datetime(2024, 1, 1, 13, 0))
        afternoon = await self._attendance(emp, datetime(2024, 1, 1, 14, 0), datetime(2024, 1, 1, 18, 0))
        self.assertEqual((await Attendance.filter(id=afternoon.id).first()).overtime_hours, 0.0)
        # The morning really started at 08:00: the day is now an hour over.
        await (await Attendance.filter(id=morning.id).first()).update(check_in=datetime(2024, 1, 1, 8, 0))
        self.assertEqual((await Attendance.filter(id=afternoon.id).first()).overtime_hours, 1.0)

    async def test_hand_entered_attendance_drafts_and_follows_its_claim(self):
        emp = await self._emp(work_schedule=(await self._split_schedule()).id)
        await self._category(emp.company_id)
        Attendance = get_model("Attendance")
        Overtime = get_model("Overtime")
        # Typed on the Attendances list: in, then the check-out filled in later.
        att = await self._attendance(emp, datetime(2024, 1, 1, 9, 0))
        await (await Attendance.filter(id=att.id).first()).update(check_out=datetime(2024, 1, 1, 20, 0))
        claim = await Overtime.filter(attendance=att.id).first()
        self.assertIsNotNone(claim)
        self.assertEqual((claim.state, claim.source, claim.hours), ("Draft", "Attendance", 2.0))
        # Corrected to 19:00 — the draft claim follows.
        await (await Attendance.filter(id=att.id).first()).update(check_out=datetime(2024, 1, 1, 19, 0))
        self.assertEqual((await Overtime.filter(id=claim.id).first()).hours, 1.0)
        # Corrected to the schedule — no overtime, so the untouched draft goes.
        await (await Attendance.filter(id=att.id).first()).update(check_out=datetime(2024, 1, 1, 18, 0))
        self.assertIsNone(await Overtime.filter(attendance=att.id).first())

    async def test_submitted_claim_is_never_rewritten(self):
        emp = await self._emp(work_schedule=(await self._split_schedule()).id)
        await self._category(emp.company_id)
        Attendance = get_model("Attendance")
        Overtime = get_model("Overtime")
        att = await self._attendance(emp, datetime(2024, 1, 1, 9, 0), datetime(2024, 1, 1, 20, 0))
        claim = await Overtime.filter(attendance=att.id).first()
        await Overtime.action_submit([claim])
        await (await Attendance.filter(id=att.id).first()).update(check_out=datetime(2024, 1, 1, 19, 0))
        fresh = await Overtime.filter(id=claim.id).first()
        self.assertEqual((fresh.state, fresh.hours), ("To Approve", 2.0))

    async def test_deleting_an_attendance_removes_its_draft_claim(self):
        emp = await self._emp(work_schedule=(await self._split_schedule()).id)
        await self._category(emp.company_id)
        Attendance = get_model("Attendance")
        att = await self._attendance(emp, datetime(2024, 1, 1, 9, 0), datetime(2024, 1, 1, 20, 0))
        claim = await get_model("Overtime").filter(attendance=att.id).first()
        self.assertIsNotNone(claim)
        await Attendance.delete([await Attendance.filter(id=att.id).first()])
        self.assertIsNone(await get_model("Overtime").filter(id=claim.id).first())


class TestPunctualityJudgesTheDay(AttendanceBase):
    """Late is the day's first arrival and Early Leave its last departure — a day split by a
    lunch clock-out is not flagged twice for being on time."""

    async def test_lunch_clock_out_is_not_late_or_early(self):
        emp = await self._emp(work_schedule=(await self._weekday_schedule()).id)
        Attendance = get_model("Attendance")
        morning = await self._attendance(emp, datetime(2024, 1, 1, 8, 0), datetime(2024, 1, 1, 12, 0))
        afternoon = await self._attendance(emp, datetime(2024, 1, 1, 12, 30), datetime(2024, 1, 1, 16, 0))
        self.assertIsNone((await Attendance.filter(id=morning.id).first()).anomaly)
        self.assertIsNone((await Attendance.filter(id=afternoon.id).first()).anomaly)

    async def test_first_arrival_and_last_departure_still_flagged(self):
        emp = await self._emp(work_schedule=(await self._weekday_schedule()).id)
        Attendance = get_model("Attendance")
        morning = await self._attendance(emp, datetime(2024, 1, 1, 8, 30), datetime(2024, 1, 1, 12, 0))
        afternoon = await self._attendance(emp, datetime(2024, 1, 1, 12, 30), datetime(2024, 1, 1, 15, 0))
        self.assertEqual((await Attendance.filter(id=morning.id).first()).anomaly, "Late")
        self.assertEqual((await Attendance.filter(id=afternoon.id).first()).anomaly, "Early Leave")
