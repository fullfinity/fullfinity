# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Helpdesk Phase 3 — SLA engine.

Covers the WorkSchedule.add_working_hours business-hours primitive (incl. holidays),
SLA materialisation on ticket create, first-response / resolution reaching,
target-stage specificity, priority/type matching, and the breach cron.
"""

import uuid
from datetime import date, datetime, timedelta
from types import SimpleNamespace

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.utils import utc_now


def _line(day, start, end):
    return SimpleNamespace(day_of_week=day, start_time=start, end_time=end, _shift_obj=None)


# Mon 2026-06-22 … Fri 2026-06-26 ; following Mon = 2026-06-29
WEEK = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")


class TestAddWorkingHours(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        WorkSchedule = get_model("WorkSchedule")
        cls.schedule = (await WorkSchedule.create(name=f"9-17 {uuid.uuid4().hex[:4]}"))[0]
        cls.lines = [_line(d, 9.0, 17.0) for d in WEEK]  # Mon–Fri 09:00–17:00

    def test_within_one_day(self):
        # Mon 10:00 + 4h = Mon 14:00
        got = self.schedule.add_working_hours(self.lines, datetime(2026, 6, 22, 10, 0), 4)
        self.assertEqual(got, datetime(2026, 6, 22, 14, 0))

    def test_spills_to_next_day(self):
        # Mon 15:00 + 4h → 2h Mon (15–17), 2h Tue (09–11) = Tue 11:00
        got = self.schedule.add_working_hours(self.lines, datetime(2026, 6, 22, 15, 0), 4)
        self.assertEqual(got, datetime(2026, 6, 23, 11, 0))

    def test_skips_weekend(self):
        # Fri 16:00 + 2h → 1h Fri (16–17), weekend skipped, 1h Mon (09–10) = Mon 10:00
        got = self.schedule.add_working_hours(self.lines, datetime(2026, 6, 26, 16, 0), 2)
        self.assertEqual(got, datetime(2026, 6, 29, 10, 0))

    def test_zero_hours_returns_start(self):
        start = datetime(2026, 6, 22, 10, 0)
        self.assertEqual(self.schedule.add_working_hours(self.lines, start, 0), start)

    async def test_skips_holiday(self):
        Holiday = get_model("WorkScheduleHoliday")
        h = (await Holiday.create(name="Closed Tue", date_from=date(2026, 6, 23), date_to=date(2026, 6, 23)))[0]
        # Mon 15:00 + 4h with Tue closed → 2h Mon, skip Tue, 2h Wed (09–11) = Wed 11:00
        got = self.schedule.add_working_hours(self.lines, datetime(2026, 6, 22, 15, 0), 4, holidays=[h])
        self.assertEqual(got, datetime(2026, 6, 24, 11, 0))


class SLABase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.admin = await cls.ensure_admin_user()

    async def _team(self, **vals):
        Team = get_model("HelpdeskTeam")
        vals.setdefault("name", f"T-{uuid.uuid4().hex[:6]}")
        return (await Team.create(**vals))[0]

    async def _policy(self, team, **vals):
        SLA = get_model("HelpdeskSLA")
        vals.setdefault("name", f"P-{uuid.uuid4().hex[:6]}")
        vals.setdefault("time_hours", 4)
        return (await SLA.create(team=team, **vals))[0]

    async def _ticket(self, team, **vals):
        Ticket = get_model("HelpdeskTicket")
        vals.setdefault("name", "SLA ticket")
        return (await Ticket.create(team=team, **vals))[0]

    async def _statuses(self, ticket):
        return await get_model("HelpdeskSLAStatus").filter(ticket=ticket).all()


class TestMaterialisation(SLABase):
    async def test_status_created_for_matching_policy(self):
        team = await self._team()
        await self._policy(team, target_kind="First Response", time_hours=4)
        ticket = await self._ticket(team)
        statuses = await self._statuses(ticket)
        self.assertEqual(len(statuses), 1)
        self.assertEqual(statuses[0].target_kind, "First Response")
        self.assertEqual(statuses[0].status, "Ongoing")
        self.assertIsNotNone(statuses[0].deadline)  # 24/7 fallback → now + 4h

    async def test_priority_filter(self):
        team = await self._team()
        await self._policy(team, priority="Urgent")
        low = await self._ticket(team, priority="Low")
        urgent = await self._ticket(team, priority="Urgent")
        self.assertEqual(len(await self._statuses(low)), 0)
        self.assertEqual(len(await self._statuses(urgent)), 1)

    async def test_inactive_policy_ignored(self):
        team = await self._team()
        await self._policy(team, active=False)
        ticket = await self._ticket(team)
        self.assertEqual(len(await self._statuses(ticket)), 0)


class TestTransitions(SLABase):
    async def test_first_response_reached_on_reply(self):
        team = await self._team()
        await self._policy(team, target_kind="First Response")
        ticket = await self._ticket(team, email="cust@example.com")
        await ticket.post_reply("On it.", author=self.admin)
        statuses = await self._statuses(ticket)
        self.assertEqual(statuses[0].status, "Reached")
        self.assertIsNotNone(statuses[0].reached_at)

    async def test_first_response_reached_from_message_panel(self):
        """An agent answers from the ticket's message panel, which posts a message and never
        calls `post_reply`. The first response must count there too — it used to be hooked
        on `post_reply` only, so every First Response target ran on to Breached."""
        team = await self._team()
        await self._policy(team, target_kind="First Response")
        ticket = await self._ticket(team, email="cust@example.com")
        await self.admin.fetch_related("contact")
        await get_model("Message").create(
            content="Looking into it.", name="Re", author=self.admin.contact,
            message_type="Message", model="HelpdeskTicket", document=ticket.id,
        )
        self.assertEqual((await self._statuses(ticket))[0].status, "Reached")

    async def test_internal_note_is_not_a_first_response(self):
        team = await self._team()
        await self._policy(team, target_kind="First Response")
        ticket = await self._ticket(team, email="cust@example.com")
        await self.admin.fetch_related("contact")
        await get_model("Message").create(
            content="Checking logs.", name="Note", author=self.admin.contact,
            message_type="Note", model="HelpdeskTicket", document=ticket.id,
        )
        self.assertEqual((await self._statuses(ticket))[0].status, "Ongoing")

    async def test_ticket_created_closed_meets_its_targets(self):
        """A ticket raised already Solved must not have clocks left running to breach."""
        team = await self._team()
        await self._policy(team, target_kind="First Response")
        await self._policy(team, target_kind="Resolution")
        solved = await get_model("HelpdeskStage").filter(is_close=True).order_by("sequence ASC").first()
        ticket = await self._ticket(team, stage=solved)
        statuses = await self._statuses(ticket)
        self.assertEqual(len(statuses), 2)
        self.assertEqual({s.status for s in statuses}, {"Reached"})

    async def test_resolution_reached_on_close_and_reverted_on_reopen(self):
        team = await self._team()
        await self._policy(team, target_kind="Resolution")
        ticket = await self._ticket(team)
        await ticket.action_close()
        self.assertEqual((await self._statuses(ticket))[0].status, "Reached")
        await ticket.action_reopen()
        self.assertEqual((await self._statuses(ticket))[0].status, "Ongoing")

    async def test_target_stage_specific_resolution(self):
        Stage = get_model("HelpdeskStage")
        team = await self._team()
        # Two closing stages; the policy targets only "Cancelled".
        cancelled = await Stage.filter(name="Cancelled").first()
        await self._policy(team, target_kind="Resolution", target_stage=cancelled)
        ticket = await self._ticket(team)
        # Close via "Solved" (a different closing stage) → not reached.
        solved = await Stage.filter(name="Solved").first()
        await ticket.update(stage=solved)
        self.assertEqual((await self._statuses(ticket))[0].status, "Ongoing")
        # Close via the target stage → reached.
        await ticket.update(stage=cancelled)
        self.assertEqual((await self._statuses(ticket))[0].status, "Reached")


class TestBreachCron(SLABase):
    async def test_overdue_ongoing_is_breached(self):
        Status = get_model("HelpdeskSLAStatus")
        team = await self._team()
        await self._policy(team)
        ticket = await self._ticket(team)
        status = (await self._statuses(ticket))[0]
        await status.update(deadline=utc_now() - timedelta(hours=1))

        n = await Status.cron_check_sla_breaches()
        self.assertGreaterEqual(n, 1)
        self.assertEqual((await Status.filter(id=status.id).first()).status, "Breached")

    async def test_reached_not_breached(self):
        Status = get_model("HelpdeskSLAStatus")
        team = await self._team()
        await self._policy(team, target_kind="Resolution")
        ticket = await self._ticket(team)
        await ticket.action_close()  # → Reached
        status = (await self._statuses(ticket))[0]
        await status.update(deadline=utc_now() - timedelta(hours=1))
        await Status.cron_check_sla_breaches()
        self.assertEqual((await Status.filter(id=status.id).first()).status, "Reached")


class TestDeadlineInTheTeamsZone(SLABase):
    """An SLA's business hours are the team's own (its schedule's clock); the ticket's arrival
    and the deadline are instants in UTC. Passed straight in, a Dubai team's 09:00 opening was
    read as 09:00 UTC and every deadline sat off by the zone's offset."""

    async def test_a_dubai_ticket_is_due_at_dubai_business_hours(self):
        from unittest import mock

        WorkSchedule, Line = get_model("WorkSchedule"), get_model("WorkScheduleLine")
        schedule = (await WorkSchedule.create(name=f"Dubai 9-17 {uuid.uuid4().hex[:4]}",
                                              timezone="Asia/Dubai"))[0]
        for day in WEEK:
            await Line.create(schedule=schedule.id, day_of_week=day, start_time=9.0, end_time=17.0)
        team = await self._team()
        await self._policy(team, target_kind="First Response", time_hours=4, work_schedule=schedule.id)

        # Monday 10:00 in Dubai = 06:00 UTC; four business hours later = 14:00 Dubai = 10:00 UTC.
        arrived = datetime(2026, 6, 22, 6, 0)
        module = "fullfinity.enterprise.helpdesk_sla.models.helpdesk_ticket_sla"
        with mock.patch(f"{module}.utc_now", return_value=arrived):
            ticket = await self._ticket(team)
        [status] = await self._statuses(ticket)
        self.assertEqual(status.deadline.replace(tzinfo=None), datetime(2026, 6, 22, 10, 0))
