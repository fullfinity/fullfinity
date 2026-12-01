# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""SLA behaviour for the ticket, re-attached to the free `HelpdeskTicket` via __inherit__.

The SLA engine is an enterprise add-on, so its lifecycle hooks live here, not in base
helpdesk. The hooks run **directly**, with no licence guard of their own and none to be added:
an install past its grace turns the agent away before any ticket operation reaches this code,
and a licensed one writes `HelpdeskSLAStatus` normally. Each override detects the stage
transition itself (the base `update()` only stamps the core `closed_at`)."""

from datetime import datetime, timedelta

from fullfinity.engine.base import *


class HelpdeskTicketSla(Model):
    __inherit__ = "HelpdeskTicket"

    # The ticket's SLA standing in one value, so the form and the board can say it without
    # opening the per-policy log. A ticket carries one clock per policy that matches it; what
    # anyone actually asks is "is this one in trouble", and the worst clock is the answer.
    sla_state = Selection(
        choices=["No SLA", "Ongoing", "Reached", "Breached"],
        default="No SLA",
        max_length=20,
        description="SLA",
        calculate="compute_sla_state",
        store=True,
        readonly=True,
        hint="The worst state across this ticket's SLA clocks.",
    )
    # The soonest clock still running — the deadline an agent is actually working against.
    # Empty once every clock has settled, which is why the state above is the thing to gate on.
    sla_deadline = Datetime(
        description="SLA Deadline",
        calculate="compute_sla_state",
        store=True,
        readonly=True,
    )

    # "SLA Targets", not "SLA": the number counts the targets this ticket is measured on
    # (First Response, Resolution — the model's own word for them), and a chip reading
    # "SLA 2" parses as the second SLA rather than as two of anything.
    sla_count = Integer(
        default=0,
        description="SLA Targets",
        aggregate=Count("sla_statuses"),
        store=False,
        hint="How many SLA targets this ticket is measured against.",
    )

    async def action_view_sla_statuses(self):
        """Drill from the smart button to this ticket's SLA clocks."""
        return await get_action(
            identifier="helpdesk_sla_status_action", global_filter=f"Q(ticket={self.id})"
        )

    @Model.calculate("sla_statuses", "sla_statuses__status", "sla_statuses__deadline")
    async def compute_sla_state(self):
        """Worst-clock-wins, in ONE query for the whole page.

        Breached outranks Ongoing outranks Reached: a breach is the thing that must be seen,
        and a ticket that is still running against a deadline is not "done" just because an
        earlier target was met. All clocks settled and none missed reads as Reached; no
        clocks at all reads as No SLA, which is different from meeting one and has to be
        distinguishable (no policy matched vs. every policy honoured).
        """
        records = [record for record in self]
        for record in records:
            record.sla_state = "No SLA"
            record.sla_deadline = None
        ids = [record.id for record in records if record.id]
        if not ids:
            return

        rank = {"Reached": 1, "Ongoing": 2, "Breached": 3}
        worst = {}
        soonest = {}
        for row in await get_model("HelpdeskSLAStatus").filter(ticket__in=ids).all():
            status = row.status or "Ongoing"
            if rank.get(status, 0) > rank.get(worst.get(row.ticket_id, ""), 0):
                worst[row.ticket_id] = status
            # Only a clock still running has a deadline worth showing.
            if status == "Ongoing" and row.deadline:
                current = soonest.get(row.ticket_id)
                if current is None or row.deadline < current:
                    soonest[row.ticket_id] = row.deadline

        for record in records:
            record.sla_state = worst.get(record.id, "No SLA")
            record.sla_deadline = soonest.get(record.id)

    # ------------------------------------------------------------------ lifecycle
    async def create(cls, records):
        result = await super().create(records)
        for ticket in result:
            await ticket._apply_slas()
            # A ticket raised straight into a closing stage (a phone call answered on the spot,
            # an import of past tickets) was answered and resolved as it was created. Without
            # this its clocks started Ongoing, nothing could ever reach them, and the breach
            # cron marked a solved ticket Breached.
            await ticket.fetch_related("stage")
            if ticket.stage and ticket.stage.is_close:
                await ticket._reach_first_response()
                await ticket._reach_resolution(ticket.stage)
        return result

    async def update(cls, records, **vals):
        # Detect the stage transition before super() consumes/derives from vals.
        new_stage = None
        is_close = None
        if "stage" in vals:
            new_stage = vals["stage"]
            if new_stage is not None and not isinstance(new_stage, Model):
                new_stage = await get_model("HelpdeskStage").filter(id=new_stage).first()
            if new_stage is not None:
                is_close = bool(new_stage.is_close)

        result = await super().update(records, **vals)

        if is_close is not None:
            for ticket in records:
                if is_close:
                    await ticket._reach_resolution(new_stage)
                else:
                    await ticket._revert_resolution()
        return result

    async def register_agent_reply(self, agent):
        """The first agent reply satisfies any First Response SLA.

        On the reply SEAM, not on `post_reply`: an agent answers from the ticket's message
        panel, which posts a message and never calls `post_reply` — hooked there, a first
        response was never recorded and every First Response target ran on to Breached."""
        await super().register_agent_reply(agent)
        await self._reach_first_response()

    # ----------------------------------------------------------------------- SLA
    async def _apply_slas(self):
        """Materialise an SLA status row (with a business-hours deadline) for every
        active policy on the ticket's team that matches it."""
        await self.fetch_related("team")
        if not self.team:
            return
        SLA = get_model("HelpdeskSLA")
        Status = get_model("HelpdeskSLAStatus")
        policies = await SLA.filter(team=self.team, active=True).all()
        start = utc_now()
        for policy in policies:
            if not policy.matches(self):
                continue
            deadline = await self._sla_deadline(policy, start)
            await Status.create(
                ticket=self,
                sla=policy,
                target_kind=policy.target_kind,
                deadline=deadline,
                status="Ongoing",
            )

    async def _sla_deadline(self, policy, start):
        """Deadline = start + policy.time_hours of business time, counted against the
        policy's (or team's) WorkSchedule and its holidays. No schedule → wall clock."""
        await policy.fetch_related("work_schedule")
        schedule = policy.work_schedule
        if not schedule:
            await self.team.fetch_related("work_schedule")
            schedule = self.team.work_schedule
        hours = policy.time_hours
        if not schedule:
            return start + timedelta(hours=hours)
        await schedule.fetch_related("lines")
        lines = schedule.lines or []
        for line in lines:
            await line.fetch_related("shift")
            line._shift_obj = line.shift
        holidays = await schedule.get_applicable_holidays(company=self.company_id)
        # The schedule counts business hours on its own clock; `start` and the stored deadline
        # are instants in UTC. Passed straight in, a Dubai team's 09:00 opening was read as
        # 09:00 UTC and every deadline sat off by the zone's offset.
        deadline = schedule.add_working_hours(lines, schedule.utc_to_wall(start), hours, holidays=holidays)
        return schedule.wall_to_utc(deadline) if deadline else deadline

    async def _reach_first_response(self):
        Status = get_model("HelpdeskSLAStatus")
        statuses = await Status.filter(
            ticket=self, target_kind="First Response", status="Ongoing"
        ).all()
        for s in statuses:
            await s.update(status="Reached", reached_at=utc_now())

    async def _reach_resolution(self, new_stage):
        """Satisfy resolution SLAs on close. A policy with a specific target_stage is
        only satisfied by that stage; otherwise any closing stage satisfies it."""
        Status = get_model("HelpdeskSLAStatus")
        statuses = await Status.filter(
            ticket=self, target_kind="Resolution", status="Ongoing"
        ).all()
        new_stage_id = new_stage.id if new_stage else None
        for s in statuses:
            await s.fetch_related("sla")
            policy = s.sla
            if policy and policy.target_stage_id and policy.target_stage_id != new_stage_id:
                continue
            await s.update(status="Reached", reached_at=utc_now())

    async def _revert_resolution(self):
        """Reopening a resolved ticket reopens its resolution SLAs."""
        Status = get_model("HelpdeskSLAStatus")
        statuses = await Status.filter(
            ticket=self, target_kind="Resolution", status="Reached"
        ).all()
        for s in statuses:
            await s.update(status="Ongoing", reached_at=None)
