# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from datetime import datetime

from fullfinity.engine.base import *


class HelpdeskSLA(Model):
    """An SLA policy: a target time (in *business hours*) for a first response or a
    resolution, applied to tickets matching the team/priority/type filters. One
    ticket can be governed by several policies."""

    _verbose_name = "Helpdesk SLA Policy"
    _order_by = ["sequence ASC", "name ASC"]

    name = Char(max_length=255, required=True, description="Name")
    sequence = Integer(default=10)
    active = Boolean(default=True)

    team = ManyToOne(
        "HelpdeskTeam",
        related_name="sla_policies",
        required=True,
        description="Team",
        on_delete="CASCADE",
    )
    priority = Selection(
        choices=["Low", "Medium", "High", "Urgent"],
        default=None,
        max_length=20,
        description="Priority",
        hint="Apply only to this priority. Leave empty for all priorities.",
    )
    ticket_type = ManyToOne(
        "HelpdeskTicketType",
        related_name="sla_policies",
        description="Ticket Type",
        on_delete="SET NULL",
        hint="Apply only to this type. Leave empty for all types.",
    )
    target_kind = Selection(
        choices=["First Response", "Resolution"],
        default="First Response",
        max_length=20,
        required=True,
        description="Target",
    )
    target_stage = ManyToOne(
        "HelpdeskStage",
        related_name="sla_policies",
        description="Target Stage",
        on_delete="SET NULL",
        hint="Resolution target: the stage that satisfies this SLA. Empty = any closing stage.",
    )
    time_hours = Float(
        default=8.0,
        required=True,
        description="Target Hours",
        hint="Business hours allowed, counted against the team's work schedule.",
    )
    work_schedule = ManyToOne(
        "WorkSchedule",
        related_name="helpdesk_slas",
        description="Work Schedule",
        on_delete="SET NULL",
        hint="Business hours for this policy. Empty = the team's schedule (24/7 if none).",
    )

    def matches(self, ticket):
        """True if this policy governs the given ticket."""
        if self.priority and ticket.priority != self.priority:
            return False
        if self.ticket_type_id and ticket.ticket_type_id != self.ticket_type_id:
            return False
        return True


class HelpdeskSLAStatus(Model):
    """Per-ticket × per-policy SLA clock. Persisted (not recomputed) so reporting
    slices on it directly and breach alerts read stamped state."""

    _verbose_name = "Helpdesk SLA Status"
    # Nothing locks: the status is a clock the system stamps (Reached on the ticket's
    # response or close, Breached by the cron, back to Ongoing on reopen); agents cannot write
    # it at all, and managers keep write access precisely to correct a mis-stamped clock.
    _controlled_edits = []
    _name_field = "sla"
    _order_by = ["deadline ASC"]

    ticket = ManyToOne(
        "HelpdeskTicket",
        related_name="sla_statuses",
        required=True,
        index=True,
        on_delete="CASCADE",
        description="Ticket",
    )
    # Labelled: the ticket's SLA Targets list heads its first column with this, and with no
    # description it read "Sla".
    sla = ManyToOne(
        "HelpdeskSLA",
        related_name="statuses",
        required=True,
        on_delete="CASCADE",
        description="SLA Policy",
    )
    target_kind = Selection(
        choices=["First Response", "Resolution"],
        max_length=20,
        description="Target",
    )
    deadline = Datetime(description="Deadline")
    reached_at = Datetime(description="Reached At")
    status = Selection(
        choices=["Ongoing", "Reached", "Breached"],
        default="Ongoing",
        max_length=20,
        description="Status",
    )

    async def cron_check_sla_breaches(cls):
        """Mark Ongoing statuses whose deadline has passed as Breached. Reporting and
        escalation read the stamped status rather than recomputing business hours."""
        now = utc_now()
        overdue = await cls.filter(
            status="Ongoing", deadline__isnotnull=True, deadline__lte=now
        ).all()
        for s in overdue:
            await s.update(status="Breached")
        return len(overdue)
