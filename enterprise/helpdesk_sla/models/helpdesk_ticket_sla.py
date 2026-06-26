"""SLA behaviour for the ticket, re-attached to the free `HelpdeskTicket` via __inherit__.

The SLA engine is an enterprise add-on, so its lifecycle hooks live here, not in base
helpdesk. The hooks run **directly** (no license guard): if the license is hard-expired the
gated `HelpdeskSLAStatus` writes raise `LicenseError` and the ticket op fails loudly — which
is acceptable given the 7-day grace period and the uninstall-to-continue path (see the
enterprise gating framework). Each override detects the stage transition itself (the base
`update()` only stamps the core `closed_at`)."""

from datetime import datetime, timedelta

from fullfinity.engine.base import *


class HelpdeskTicketSla(Model):
    __inherit__ = "HelpdeskTicket"

    # ------------------------------------------------------------------ lifecycle
    async def create(cls, records):
        result = await super().create(records)
        for ticket in result:
            await ticket._apply_slas()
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

    async def post_reply(self, body, author=None):
        """The first agent reply satisfies any First Response SLA."""
        message = await super().post_reply(body, author=author)
        await self._reach_first_response()
        return message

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
        start = datetime.now()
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
        hours = policy.time_hours or 0
        if not schedule:
            return start + timedelta(hours=hours)
        await schedule.fetch_related("lines")
        lines = schedule.lines or []
        for line in lines:
            await line.fetch_related("shift")
            line._shift_obj = line.shift
        holidays = await schedule.get_applicable_holidays(company=self.company_id)
        return schedule.add_working_hours(lines, start, hours, holidays=holidays)

    async def _reach_first_response(self):
        Status = get_model("HelpdeskSLAStatus")
        statuses = await Status.filter(
            ticket=self, target_kind="First Response", status="Ongoing"
        ).all()
        for s in statuses:
            await s.update(status="Reached", reached_at=datetime.now())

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
            await s.update(status="Reached", reached_at=datetime.now())

    async def _revert_resolution(self):
        """Reopening a resolved ticket reopens its resolution SLAs."""
        Status = get_model("HelpdeskSLAStatus")
        statuses = await Status.filter(
            ticket=self, target_kind="Resolution", status="Reached"
        ).all()
        for s in statuses:
            await s.update(status="Ongoing", reached_at=None)
