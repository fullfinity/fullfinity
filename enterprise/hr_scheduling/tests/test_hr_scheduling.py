# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Scheduling (shift scheduling) tests.

Covers the shift's computed fields (label, hours, role colour), double-booking and
approved-leave conflict detection, the "allow open shifts" enforcement toggle, and the
per-employee non-working bands that shade the board (Work Schedule off-hours + leave).
"""

from datetime import datetime, date, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError, ValidationError
from fullfinity.engine.Q import Q


class TestWorkShift(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        await cls.ensure_admin_user()
        cls.company = await get_model("Company").filter().first()
        cls.schedule = await cls._standard_schedule()
        cls.emp = await cls._employee("Scheduling Test Alice", cls.schedule)
        cls.role = await get_model("ShiftRole").create(name="Test Cashier", color="#123456")

    @classmethod
    async def _standard_schedule(cls):
        WorkSchedule = get_model("WorkSchedule")
        WorkScheduleLine = get_model("WorkScheduleLine")
        sched = await WorkSchedule.create(name="Scheduling Test 9-5", timezone="UTC")
        for day in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday"):
            await WorkScheduleLine.create(
                schedule=sched, day_of_week=day, start_time=9.0, end_time=17.0
            )
        return sched

    @classmethod
    async def _employee(cls, name, schedule):
        return await get_model("Employee").create(
            name=name, work_schedule=schedule, company=cls.company
        )

    async def _shift(self, **extra):
        vals = dict(
            employee=self.emp,
            role=self.role,
            start_datetime=datetime(2026, 3, 2, 9, 0),   # a Monday
            end_datetime=datetime(2026, 3, 2, 17, 0),
        )
        vals.update(extra)
        return await get_model("WorkShift").create(**vals)

    async def _reload(self, shift):
        return await get_model("WorkShift").filter(id=shift.id).first()

    # ------------------------------------------------------------------ computed
    async def test_hours_and_label_and_colour(self):
        shift = await self._shift()
        shift = await self._reload(shift)
        self.assertEqual(shift.allocated_hours, 8.0)
        # role colour flows onto the bar
        self.assertEqual(shift.color, "#123456")
        # label names the role and the assignee
        self.assertIn("Test Cashier", shift.name)
        self.assertIn("Scheduling Test Alice", shift.name)

    async def test_open_shift_label_and_colour(self):
        shift = await self._shift(employee=None, role=None, state="Draft")
        shift = await self._reload(shift)
        self.assertIn("Open", shift.name)
        self.assertIn("Shift", shift.name)
        # no role + draft → muted grey
        self.assertEqual(shift.color, "#ADB5BD")

    # ------------------------------------------------------------------ conflicts
    async def test_double_booking_flags_conflict(self):
        a = await self._shift()
        b = await self._shift(
            start_datetime=datetime(2026, 3, 2, 12, 0),
            end_datetime=datetime(2026, 3, 2, 20, 0),
        )
        a, b = await self._reload(a), await self._reload(b)
        self.assertTrue(a.has_conflict)
        self.assertTrue(b.has_conflict)

    async def test_non_overlapping_no_conflict(self):
        a = await self._shift(
            start_datetime=datetime(2026, 3, 9, 9, 0),
            end_datetime=datetime(2026, 3, 9, 13, 0),
        )
        b = await self._shift(
            start_datetime=datetime(2026, 3, 9, 13, 0),
            end_datetime=datetime(2026, 3, 9, 17, 0),
        )
        a, b = await self._reload(a), await self._reload(b)
        self.assertFalse(a.has_conflict)
        self.assertFalse(b.has_conflict)

    async def test_approved_leave_flags_conflict(self):
        emp = await self._employee("Scheduling Test Bob", self.schedule)
        TimeOffType = get_model("TimeOffType")
        ltype = await TimeOffType.filter().first()
        if not ltype:
            self.skipTest("No leave type available")
        await get_model("TimeOffRequest").create(
            employee=emp,
            time_off_type=ltype,
            date_from=date(2026, 4, 6),
            date_to=date(2026, 4, 10),
            state="Approved",
        )
        shift = await self._shift(
            employee=emp,
            start_datetime=datetime(2026, 4, 7, 9, 0),
            end_datetime=datetime(2026, 4, 7, 17, 0),
        )
        shift = await self._reload(shift)
        self.assertTrue(shift.has_conflict)

    async def test_time_off_approved_after_planning_flags_the_shift(self):
        """The shift exists first; the leave is approved later. The flag must follow —
        it used to stay clear, so "Conflicts only" missed a shift on a day off."""
        emp = await self._employee("Scheduling Test Late Leave", self.schedule)
        ltype = await get_model("TimeOffType").filter().first()
        if not ltype:
            self.skipTest("No leave type available")
        shift = await self._shift(
            employee=emp,
            start_datetime=datetime(2026, 4, 14, 9, 0),
            end_datetime=datetime(2026, 4, 14, 17, 0),
        )
        self.assertFalse((await self._reload(shift)).has_conflict)
        leave = (await get_model("TimeOffRequest").create(
            employee=emp, time_off_type=ltype,
            date_from=date(2026, 4, 13), date_to=date(2026, 4, 15), state="Draft",
        ))[0]
        self.assertFalse((await self._reload(shift)).has_conflict)
        await leave.update(state="Approved")
        self.assertTrue((await self._reload(shift)).has_conflict)
        await leave.update(state="Refused")
        self.assertFalse((await self._reload(shift)).has_conflict)

    # ------------------------------------------------------------------ open-shift toggle
    async def test_open_shift_blocked_when_disabled(self):
        CompanyConfig = get_model("CompanyConfig")
        await CompanyConfig.set_value("scheduling_open_shifts", False, self.company.id)
        try:
            with self.assertRaises(ValidationError):
                await self._shift(employee=None, department=None, company=self.company)
        finally:
            await CompanyConfig.set_value("scheduling_open_shifts", True, self.company.id)

    # ------------------------------------------------------------------ availability
    async def test_approved_availability_flags_conflict(self):
        emp = await self._employee("Scheduling Test Cara", self.schedule)
        # Declared unavailable every Monday, approved.
        await get_model("EmployeeAvailability").create(
            employee=emp, recurrence="Weekly", weekday="Monday", all_day=True, state="Approved",
        )
        shift = await self._shift(
            employee=emp,
            start_datetime=datetime(2026, 3, 2, 9, 0),   # a Monday
            end_datetime=datetime(2026, 3, 2, 17, 0),
        )
        shift = await self._reload(shift)
        self.assertTrue(shift.has_conflict)

    # ------------------------------------------------------------------ bidding
    async def test_bid_accept_assigns_and_declines_siblings(self):
        emp1 = await self._employee("Scheduling Bidder One", self.schedule)
        emp2 = await self._employee("Scheduling Bidder Two", self.schedule)
        openshift = await self._shift(
            employee=None, role=self.role, state="Published",
            start_datetime=datetime(2026, 5, 4, 9, 0),
            end_datetime=datetime(2026, 5, 4, 17, 0),
        )
        Bid = get_model("ShiftBid")
        bid1 = await Bid.create(shift=openshift, employee=emp1)
        bid2 = await Bid.create(shift=openshift, employee=emp2)
        await Bid._accept_one(bid1)
        openshift = await self._reload(openshift)
        bid1 = await Bid.filter(id=bid1.id).first()
        bid2 = await Bid.filter(id=bid2.id).first()
        self.assertEqual(openshift.employee_id, emp1.id)
        self.assertEqual(bid1.state, "Accepted")
        self.assertEqual(bid2.state, "Declined")

    # ------------------------------------------------------------------ board shading
    async def test_unavailability_map_shades_offhours(self):
        WorkShift = get_model("WorkShift")
        bands = await WorkShift.unavailability_map("2026-03-02", "2026-03-09")
        self.assertIn(self.emp.id, bands)
        emp_bands = bands[self.emp.id]
        self.assertTrue(emp_bands)
        for start_iso, end_iso in emp_bands:
            self.assertLess(start_iso, end_iso)
        # The weekend (Sat 2026-03-07) is fully non-working.
        covers_saturday = any(
            start_iso <= "2026-03-07T12:00:00" <= end_iso for start_iso, end_iso in emp_bands
        )
        self.assertTrue(covers_saturday)

    # ------------------------------------------------------------------ scheduler board + actions
    async def test_scheduler_board_pivots_on_axis(self):
        WorkShift = get_model("WorkShift")
        await self._shift(
            start_datetime=datetime(2026, 6, 1, 9, 0),
            end_datetime=datetime(2026, 6, 1, 17, 0),
        )
        # Axis = employee: rows are ALL employees (incl. ones with no shift), each shift
        # tagged with its row_id (= the employee).
        board = await WorkShift.scheduler_board(group_by="employee", date_from="2026-06-01", date_to="2026-06-08")
        self.assertEqual(board["axis"], "employee")
        self.assertEqual(len(board["days"]), 7)
        for key in ("rows", "shifts", "unscheduled", "availability"):
            self.assertIn(key, board)
        self.assertTrue(any(r["id"] == self.emp.id for r in board["rows"]))  # empty-capable dimension
        self.assertTrue(any(s["row_id"] == self.emp.id for s in board["shifts"]))
        # Availability shading present only for the employee axis.
        self.assertTrue(board["availability"])

        # Axis = role: rows become roles; the same shift is now tagged by its role.
        role_board = await WorkShift.scheduler_board(group_by="role", date_from="2026-06-01", date_to="2026-06-08")
        self.assertEqual(role_board["axis"], "role")
        self.assertTrue(any(r["id"] == self.role.id for r in role_board["rows"]))
        self.assertTrue(any(s["row_id"] == self.role.id for s in role_board["shifts"]))
        self.assertFalse(role_board["availability"])  # not people → no shading

    async def test_scheduler_board_single_day_window(self):
        # The board's Day period asks for a ONE-day window (date_to = date_from + 1). An
        # off-by-one either side is silent: the board just renders fewer day columns, or
        # none at all, with nothing raised. The client-side half of this is pinned by
        # app/src/utils/dateUtils.tzArithmetic.test.js.
        WorkShift = get_model("WorkShift")
        await self._shift(
            start_datetime=datetime(2026, 6, 15, 9, 0),
            end_datetime=datetime(2026, 6, 15, 17, 0),
        )
        board = await WorkShift.scheduler_board(
            group_by="employee", date_from="2026-06-15", date_to="2026-06-16"
        )
        self.assertEqual(board["days"], ["2026-06-15"])

    async def test_scheduler_board_covers_overnight_shifts(self):
        # A night shift crosses midnight. The board draws it on BOTH days it touches, so it
        # has to be returned for a window it merely overlaps — a shift that began the
        # evening before the first column still occupies that column's small hours. Keying
        # the window on the start alone left that morning looking free, silently.
        WorkShift = get_model("WorkShift")
        night = await self._shift(
            start_datetime=datetime(2026, 5, 3, 22, 0),   # Sunday night
            end_datetime=datetime(2026, 5, 4, 6, 0),      # into Monday morning
        )
        board = await WorkShift.scheduler_board(
            group_by="employee", date_from="2026-05-04", date_to="2026-05-11"
        )
        self.assertIn(night.id, [s["id"] for s in board["shifts"]])

    async def test_scheduler_board_path_axis(self):
        # Group by a PATH one hop off the shift: employee__work_schedule. Rows become
        # WorkSchedules; a shift maps to its employee's schedule.
        WorkShift = get_model("WorkShift")
        await self._shift(
            start_datetime=datetime(2026, 9, 7, 9, 0), end_datetime=datetime(2026, 9, 7, 17, 0),
        )
        board = await WorkShift.scheduler_board(group_by="employee__work_schedule", date_from="2026-09-07", date_to="2026-09-14")
        self.assertEqual(board["axis"], "employee__work_schedule")
        self.assertFalse(board["settable"])  # a path axis is view-only
        self.assertTrue(any(r["id"] == self.schedule.id for r in board["rows"]))
        self.assertTrue(any(s["row_id"] == self.schedule.id for s in board["shifts"]))

    async def test_scheduler_board_sections_and_capacity(self):
        # Rows group one level up by a field on the ROW's own model. Which fields qualify
        # depends on that model, so the board sends the leaf of every axis it offers and
        # is told back which resolve — nothing about the pairing is hardcoded per axis.
        WorkShift = get_model("WorkShift")
        candidates = [
            "employee", "role", "department", "template",
            "employee__work_schedule", "employee__job_position", "employee__work_location",
        ]
        board = await WorkShift.scheduler_board(
            group_by="employee", date_from="2026-03-02", date_to="2026-03-09",
            section_by="employee__work_schedule", section_candidates=candidates,
        )
        # Fields that exist on Employee qualify; ones that only exist on the shift do not.
        self.assertIn("work_schedule", board["section_options"])
        self.assertIn("job_position", board["section_options"])
        self.assertNotIn("role", board["section_options"])
        self.assertNotIn("template", board["section_options"])
        self.assertNotIn("employee", board["section_options"])  # never section by the row itself
        self.assertEqual(board["section"], "work_schedule")

        mine = next(r for r in board["rows"] if r["id"] == self.emp.id)
        self.assertEqual(mine["section_id"], self.schedule.id)
        self.assertEqual(mine["section_label"], self.schedule.name)

        # Capacity is the window MINUS the shading, so it can never disagree with what the
        # row draws: a 9-5 five-day schedule leaves 40h over a seven-day window.
        self.assertEqual(board["capacity"][str(self.emp.id)], 40.0)

    async def _staff_with_leave_and_availability(self, n, tag):
        """``n`` employees on the shared schedule, each with approved leave on Tuesday
        and an approved all-day Wednesday unavailability in the week of 2026-03-02."""
        ltype = await get_model("TimeOffType").filter().first()
        if not ltype:
            self.skipTest("No leave type available")
        emps = []
        for i in range(n):
            emp = await self._employee(f"Scheduling Load {tag} {i}", self.schedule)
            await get_model("TimeOffRequest").create(
                employee=emp, time_off_type=ltype,
                date_from=date(2026, 3, 3), date_to=date(2026, 3, 3), state="Approved",
            )
            await get_model("EmployeeAvailability").create(
                employee=emp, recurrence="Weekly", weekday="Wednesday", all_day=True,
                state="Approved",
            )
            emps.append(emp)
        return emps

    async def test_board_availability_cost_does_not_grow_with_headcount(self):
        # The board asks for every row's shading and capacity on every load. Reading
        # each employee's schedule, leave and unavailability separately made each click
        # cost several queries per employee; adding people must add none.
        WorkShift = get_model("WorkShift")
        await self._staff_with_leave_and_availability(2, "A")
        await WorkShift.availability_and_capacity("2026-03-02", "2026-03-09")  # warm caches
        async with self.count_queries() as few:
            await WorkShift.availability_and_capacity("2026-03-02", "2026-03-09")
        emps = await self._staff_with_leave_and_availability(10, "B")
        async with self.count_queries() as many:
            bands, capacity = await WorkShift.availability_and_capacity("2026-03-02", "2026-03-09")
        self.assertLessEqual(len(many), len(few), "\n".join(many))

        # And the answer is still each employee's own: 9-5 Mon-Fri, minus a Tuesday
        # off and an unavailable Wednesday, leaves 24h of the 40 — one band from Monday
        # evening to Thursday morning.
        for emp in emps:
            self.assertEqual(capacity[emp.id], 24.0)
            self.assertIn(["2026-03-02T17:00:00", "2026-03-05T09:00:00"], bands[emp.id])

    async def test_scheduler_board_rejects_an_unresolvable_section(self):
        # A section field that isn't on the row model is ignored, not applied blindly.
        WorkShift = get_model("WorkShift")
        board = await WorkShift.scheduler_board(
            group_by="employee", date_from="2026-03-02", date_to="2026-03-09",
            section_by="template", section_candidates=["template"],
        )
        self.assertIsNone(board["section"])
        self.assertTrue(all(r.get("section_id") is None for r in board["rows"]))

    async def test_scheduler_board_open_and_unscheduled(self):
        WorkShift = get_model("WorkShift")
        # An open shift (no employee) → row_id null on the employee axis.
        await self._shift(
            employee=None, role=self.role, state="Published",
            start_datetime=datetime(2026, 8, 3, 9, 0), end_datetime=datetime(2026, 8, 3, 17, 0),
        )
        board = await WorkShift.scheduler_board(group_by="employee", date_from="2026-08-03", date_to="2026-08-10")
        self.assertTrue(any(s["row_id"] is None for s in board["shifts"]))

    async def test_quick_create_publish_and_copy(self):
        WorkShift = get_model("WorkShift")
        res = await WorkShift.quick_create(
            employee_id=self.emp.id, date="2026-07-06", start_hour=9.0, end_hour=17.0, role_id=self.role.id,
        )
        created = await WorkShift.filter(id=res["id"]).first()
        self.assertEqual(created.allocated_hours, 8.0)
        self.assertEqual(created.state, "Draft")

        pub = await WorkShift.publish_week("2026-07-06", "2026-07-13")
        self.assertGreaterEqual(pub["count"], 1)
        created = await WorkShift.filter(id=res["id"]).first()
        self.assertEqual(created.state, "Published")

        cop = await WorkShift.copy_week("2026-07-06", "2026-07-13")
        self.assertGreaterEqual(cop["count"], 1)
        # The copy lands a week later, as a draft.
        copied = await WorkShift.filter(
            Q(employee=self.emp.id)
            & Q(start_datetime__gte=datetime(2026, 7, 13))
            & Q(start_datetime__lt=datetime(2026, 7, 20))
        ).first()
        self.assertIsNotNone(copied)
        self.assertEqual(copied.state, "Draft")

    # ------------------------------------------------------------------ publish notice
    async def test_publish_notice_uses_the_readers_date_format(self):
        # The employee reads this message, so the dates are in THEIR format. They used to
        # go out as `2026-03-02` for everyone — an ISO timestamp reads as a date format to
        # whoever wrote it and as nothing in particular to whoever receives it.
        WorkShift = get_model("WorkShift")
        language = await get_model("Language").filter(code="en").first()
        original = language.date_format
        await language.update(date_format="DD/MM/YYYY")
        try:
            contact = await get_model("Contact").create(
                name="Scheduling Notice Reader", email="reader@example.com", language=language,
            )
            emp = await get_model("Employee").create(
                name="Scheduling Notice Employee", work_schedule=self.schedule,
                company=self.company, work_contact=contact,
            )
            shift = await self._shift(employee=emp, start_datetime=datetime(2026, 3, 2, 9, 0),
                                      end_datetime=datetime(2026, 3, 2, 17, 0))
            _subject, body = await WorkShift.publish_notice(contact.id, [shift])
            self.assertIn("02/03/2026", body)
            self.assertNotIn("2026-03-02", body)
        finally:
            await language.update(date_format=original)

    async def test_publish_notice_spans_a_range_and_counts(self):
        WorkShift = get_model("WorkShift")
        contact = await get_model("Contact").create(name="Range Reader", email="range@example.com")
        emp = await get_model("Employee").create(
            name="Range Employee", work_schedule=self.schedule, company=self.company, work_contact=contact,
        )
        one = await self._shift(employee=emp, start_datetime=datetime(2026, 4, 6, 9, 0),
                                end_datetime=datetime(2026, 4, 6, 17, 0))
        # A single shift names one day, not a range of one day to itself.
        _s, body = await WorkShift.publish_notice(contact.id, [one])
        self.assertNotIn("–", body)
        self.assertIn("1 shift", body)

        two = await self._shift(employee=emp, start_datetime=datetime(2026, 4, 9, 9, 0),
                                end_datetime=datetime(2026, 4, 9, 17, 0))
        # Order is the composer's job — the caller must not have to pre-sort.
        _s, body = await WorkShift.publish_notice(contact.id, [two, one])
        self.assertIn("–", body)
        self.assertIn("2 shifts", body)

    # ------------------------------------------------------------------ recurring shifts
    async def test_repeat_weekly_clones_and_is_idempotent(self):
        WorkShift = get_model("WorkShift")
        CompanyConfig = get_model("CompanyConfig")
        await CompanyConfig.set_value("scheduling_recurrence_weeks", 4, self.company.id)
        base = await self._shift(
            employee=self.emp, role=self.role, company=self.company,
            start_datetime=datetime(2026, 10, 5, 9, 0),   # a Monday
            end_datetime=datetime(2026, 10, 5, 17, 0),
        )
        res = await WorkShift.action_repeat([base])
        self.assertEqual(res["count"], 4)
        # The first clone lands exactly one week on, as a Draft.
        wk1 = await WorkShift.filter(
            Q(employee=self.emp.id) & Q(start_datetime=datetime(2026, 10, 12, 9, 0))
        ).first()
        self.assertIsNotNone(wk1)
        self.assertEqual(wk1.state, "Draft")
        # Re-running skips weeks that already hold the identical shift → no doubles.
        again = await WorkShift.action_repeat([base])
        self.assertEqual(again["count"], 0)

    # ------------------------------------------------------------------ shift swaps
    async def test_swap_approve_reassigns_and_declines_siblings(self):
        WorkShift = get_model("WorkShift")
        Swap = get_model("ShiftSwap")
        emp1 = await self._employee("Scheduling Swap Owner", self.schedule)
        emp2 = await self._employee("Scheduling Swap Taker", self.schedule)
        emp3 = await self._employee("Scheduling Swap Other", self.schedule)
        shift = await self._shift(
            employee=emp1, role=self.role, state="Published", company=self.company,
            start_datetime=datetime(2026, 11, 2, 9, 0),
            end_datetime=datetime(2026, 11, 2, 17, 0),
        )
        # Owner offers it; two colleagues put claims in.
        s_taker = await Swap.create([{"shift": shift, "offered_by": emp1}])
        s_other = await Swap.create([{"shift": shift, "offered_by": emp1}])
        await s_taker[0].update(claimed_by=emp2, state="Claimed")
        await s_other[0].update(claimed_by=emp3, state="Claimed")
        await Swap._approve_one(s_taker[0])
        shift = await self._reload(shift)
        s_taker = await Swap.filter(id=s_taker[0].id).first()
        s_other = await Swap.filter(id=s_other[0].id).first()
        self.assertEqual(shift.employee_id, emp2.id)         # shift handed over
        self.assertEqual(s_taker.state, "Approved")
        self.assertEqual(s_other.state, "Declined")          # sibling claim closed out
        # Company was inherited from the shift on create (record-rule scope).
        self.assertEqual(s_taker.company_id, self.company.id)

    async def test_swap_decline_guard_on_approved(self):
        Swap = get_model("ShiftSwap")
        emp1 = await self._employee("Scheduling Swap G1", self.schedule)
        shift = await self._shift(
            employee=emp1, state="Published", company=self.company,
            start_datetime=datetime(2026, 11, 9, 9, 0), end_datetime=datetime(2026, 11, 9, 17, 0),
        )
        swap = await Swap.create([{"shift": shift, "offered_by": emp1, "state": "Approved"}])
        with self.assertRaises(Exception):
            await Swap.action_decline([swap[0]])

    # ------------------------------------------------------------------ notify on publish
    async def test_publish_notifies_scheduled_employee(self):
        WorkShift = get_model("WorkShift")
        Contact = get_model("Contact")
        Message = get_model("Message")
        # Run as an admin with a real contact so a message can be authored, and give the
        # employee a work contact so they can be reached.
        admin = await self.ensure_admin_user()
        self.act_as(admin)
        author = await Contact.create(name="Planner Contact", email="planner@example.com")
        emp_contact = await Contact.create(name="Roster Contact", email="rostered@example.com")
        await admin.update(contact=author[0])
        emp = await self._employee("Scheduling Notify Emp", self.schedule)
        await emp.update(work_contact=emp_contact[0])
        await self._shift(
            employee=emp, state="Draft", company=self.company,
            start_datetime=datetime(2026, 12, 7, 9, 0), end_datetime=datetime(2026, 12, 7, 17, 0),
        )
        pub = await WorkShift.publish_week("2026-12-07", "2026-12-14")
        self.assertGreaterEqual(pub["count"], 1)
        msg = await Message.filter(Q(model="Employee") & Q(document=emp.id)).first()
        self.assertIsNotNone(msg)


class TestShiftFromTemplate(TestCase):
    """A template fills a shift's times (on the shift's own day) and its role when it has
    none — on a shift created through the API or a planning tool as much as on the form."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        await cls.ensure_admin_user()
        cls.company = await get_model("Company").filter().first()
        cls.role = await get_model("ShiftRole").create(name="Template Barista", color="#654321")
        cls.other_role = await get_model("ShiftRole").create(name="Template Host", color="#112233")
        cls.morning = await get_model("ShiftTemplate").create(
            name="Template Morning", start_time=6.5, end_time=14.0, role=cls.role,
        )
        cls.night = await get_model("ShiftTemplate").create(
            name="Template Night", start_time=22.0, end_time=6.0,
        )

    async def _reload(self, shift):
        return await get_model("WorkShift").filter(id=shift.id).first()

    async def test_an_api_shift_takes_the_templates_times_and_role(self):
        shift = await get_model("WorkShift").create(
            template=self.morning, start_datetime=datetime(2026, 3, 3, 0, 0),
            company=self.company,
        )
        shift = await self._reload(shift)
        self.assertEqual(shift.start_datetime.replace(tzinfo=None), datetime(2026, 3, 3, 0, 0),
                         "a start given with the template stands")
        self.assertEqual(shift.end_datetime.replace(tzinfo=None), datetime(2026, 3, 3, 14, 0))
        self.assertEqual(shift.role_id, self.role.id)

    async def test_given_times_and_role_stand(self):
        shift = await get_model("WorkShift").create(
            template=self.morning, role=self.other_role,
            start_datetime=datetime(2026, 3, 3, 8, 0), end_datetime=datetime(2026, 3, 3, 12, 0),
            company=self.company,
        )
        shift = await self._reload(shift)
        self.assertEqual(shift.end_datetime.replace(tzinfo=None), datetime(2026, 3, 3, 12, 0))
        self.assertEqual(shift.role_id, self.other_role.id)

    async def test_changing_the_template_derives_the_times_again(self):
        shift = await get_model("WorkShift").create(
            start_datetime=datetime(2026, 3, 4, 9, 0), end_datetime=datetime(2026, 3, 4, 17, 0),
            role=self.other_role, company=self.company,
        )
        await shift.update(template=self.night.id)
        shift = await self._reload(shift)
        self.assertEqual(shift.start_datetime.replace(tzinfo=None), datetime(2026, 3, 4, 22, 0))
        self.assertEqual(shift.end_datetime.replace(tzinfo=None), datetime(2026, 3, 5, 6, 0),
                         "an overnight template ends the next day")
        self.assertEqual(shift.role_id, self.other_role.id, "a role already set stands")

    async def test_the_form_fills_the_same_times(self):
        shift = await get_model("WorkShift").create(
            start_datetime=datetime(2026, 3, 4, 9, 0), end_datetime=datetime(2026, 3, 4, 17, 0),
            company=self.company,
        )
        on_form = await get_model("WorkShift").new({"id": shift.id, "template": self.morning.id}, False)
        on_form, changed = await on_form.trigger_ui_effects("template")
        self.assertEqual(on_form.start_datetime.replace(tzinfo=None), datetime(2026, 3, 4, 6, 30))
        self.assertEqual(on_form.end_datetime.replace(tzinfo=None), datetime(2026, 3, 4, 14, 0))
        self.assertEqual(on_form.role.id, self.role.id)
        for field in ("start_datetime", "end_datetime", "role"):
            self.assertIn(field, changed)


class TestSchedulingControlledEdits(TestCase):
    """The decided-request freezes (`_controlled_edits`) on bids, swaps and availability,
    checked as a real planner — the harness's ambient elevate() bypasses the freeze. The
    planner's buttons are run as that role too, so accepting a bid / approving a swap (both of
    which reassign a PUBLISHED shift) are shown to still go through."""

    ROLE = "scheduling_manager_group"

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        await cls.ensure_admin_user()
        cls.company = await get_model("Company").filter().first()

    async def _employee(self, name):
        return await get_model("Employee").create(name=name, company=self.company)

    async def _shift(self, employee, day):
        return await get_model("WorkShift").create(
            employee=employee, state="Published", company=self.company,
            start_datetime=datetime(2026, 6, day, 9, 0), end_datetime=datetime(2026, 6, day, 17, 0),
        )

    async def test_accepted_bid_is_frozen(self):
        Bid = get_model("ShiftBid")
        WorkShift = get_model("WorkShift")
        emp1 = await self._employee("Freeze Bidder One")
        emp2 = await self._employee("Freeze Bidder Two")
        shift = await self._shift(None, 1)
        bid1 = await Bid.create(shift=shift, employee=emp1)
        bid2 = await Bid.create(shift=shift, employee=emp2)
        async with self.act_as_role(self.ROLE):
            await Bid.action_accept([await Bid.filter(id=bid1.id).first()])
            self.assertEqual((await WorkShift.filter(id=shift.id).first()).employee_id, emp1.id)
            # A published shift stays editable for the planner (WorkShift declares no lock).
            await WorkShift.update([await WorkShift.filter(id=shift.id).first()], notes="Bring keys")
            for decided in (bid1, bid2):
                with self.assertRaises(UserError):
                    await Bid.update([await Bid.filter(id=decided.id).first()], note="Changed")
            with self.assertRaises(UserError):
                await Bid.delete([await Bid.filter(id=bid1.id).first()])
        self.assertEqual((await Bid.filter(id=bid2.id).first()).state, "Declined")

    async def test_approved_swap_is_frozen(self):
        Swap = get_model("ShiftSwap")
        owner = await self._employee("Freeze Swap Owner")
        taker = await self._employee("Freeze Swap Taker")
        other = await self._employee("Freeze Swap Other")
        shift = await self._shift(owner, 8)
        s_taker = (await Swap.create([{"shift": shift, "offered_by": owner}]))[0]
        s_other = (await Swap.create([{"shift": shift, "offered_by": owner}]))[0]
        await s_taker.update(claimed_by=taker, state="Claimed")
        await s_other.update(claimed_by=other, state="Claimed")
        async with self.act_as_role(self.ROLE):
            await Swap.action_approve([await Swap.filter(id=s_taker.id).first()])
            for decided in (s_taker, s_other):
                with self.assertRaises(UserError):
                    await Swap.update([await Swap.filter(id=decided.id).first()], note="Changed")
        self.assertEqual((await get_model("WorkShift").filter(id=shift.id).first()).employee_id, taker.id)
        self.assertEqual((await Swap.filter(id=s_other.id).first()).state, "Declined")

    async def test_approved_availability_is_frozen_but_can_be_declined(self):
        Availability = get_model("EmployeeAvailability")
        emp = await self._employee("Freeze Availability")
        rule = (await Availability.create(employee=emp, recurrence="Weekly", weekday="Sunday"))[0]
        async with self.act_as_role(self.ROLE):
            await Availability.action_approve([await Availability.filter(id=rule.id).first()])
            with self.assertRaises(UserError):
                await Availability.update(
                    [await Availability.filter(id=rule.id).first()], weekday="Monday",
                )
            await Availability.action_decline([await Availability.filter(id=rule.id).first()])
            with self.assertRaises(UserError):
                await Availability.update(
                    [await Availability.filter(id=rule.id).first()], reason="Changed",
                )
        fresh = await Availability.filter(id=rule.id).first()
        self.assertEqual((fresh.state, fresh.weekday), ("Declined", "Sunday"))
