# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class TimesheetHelpdesk(Model):
    """The support ticket a timesheet was logged against.

    Time-on-ticket is a billable-support concern — most support teams don't track hours —
    so it lives in this billing bridge, NOT in base helpdesk. The contract draw-down and
    invoice flow in this module read ticket time through this link.
    """

    __inherit__ = "Timesheet"

    ticket = ManyToOne(
        "HelpdeskTicket",
        related_name="timesheets",
        on_delete="CASCADE",
        description="Ticket",
    )

    async def _work_labels(cls, records):
        """Time logged on a ticket is named "Subject — Customer" in the shared Work column (the
        approval queue), as time on a task is named "Task — Project"."""
        labels = await super()._work_labels(records)
        for record in records:
            if record.id in labels or not record.ticket_id:
                continue
            await record.fetch_related("ticket", "ticket__contact")  # delegates to the whole page
            customer = record.ticket.contact
            labels[record.id] = f"{record.ticket.name} — {customer.name}" if customer else record.ticket.name
        return labels


class HelpdeskTicketTimesheets(Model):
    """The reverse side: a ticket's logged time."""

    __inherit__ = "HelpdeskTicket"

    timesheets = OneToMany(
        "Timesheet",
        related_name="ticket",
        description="Timesheets",
    )
