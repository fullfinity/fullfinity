# SPDX-License-Identifier: Apache-2.0
import logging
from datetime import datetime, time, timedelta

from fullfinity.engine.base import *

from ._recurrence import meter_due_at, next_date

_logger = logging.getLogger(__name__)


class MaintenancePlan(Model):
    """A preventive maintenance ROUTINE, applied to any number of equipment units.

    The plan says what to do and how often — time-based (Calendar: every N
    days/weeks/months/years) or usage-based (Meter: every N meter units) — and what to stamp
    on each request. Each covered unit is a `MaintenancePlanLine` carrying its own schedule
    (next due date, meter at last service), so thirty units on one routine keep thirty
    independent cadences. A daily cron materialises each unit's due request ahead of time
    (lead time) and advances that unit's schedule."""

    _verbose_name = "Maintenance Plan"
    # Units carry the due dates, so a plan has no single one to sort by; the list shows the
    # earliest unit's instead (`earliest_due_date`).
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, index=True, description="Plan Name")
    active = Boolean(default=True, description="Active")

    # --- stamped onto each generated request ---
    team = ManyToOne("MaintenanceTeam", related_name="plans", description="Team", on_delete="SET NULL")
    technician = ManyToOne(
        "User",
        related_name="plan_maintenance",
        description="Technician",
        on_delete="SET NULL",
        filter="Q(groups__identifier='core_internal')",
    )
    priority = Selection(
        choices=["Low", "Medium", "High", "Urgent"],
        default="Medium",
        max_length=20,
        description="Priority",
    )
    duration = Float(default=0.0, description="Duration (hours)")
    instructions = Text(description="Instructions")

    # --- cadence ---
    trigger = Selection(
        choices=["Calendar", "Meter"],
        default="Calendar",
        max_length=20,
        description="Trigger",
        hint="Calendar: recur on a time interval.\nMeter: recur every N meter units of usage.",
    )
    interval_count = Integer(default=1, description="Every", hint="Number of interval units between services.")
    interval_unit = Selection(
        choices=["Day", "Week", "Month", "Year"],
        default="Month",
        max_length=10,
        description="Interval",
    )
    repeat_from = Selection(
        choices=["Scheduled Date", "Completion Date"],
        default="Scheduled Date",
        max_length=20,
        description="Repeat From",
        hint=(
            "Scheduled Date: the next service follows a fixed cadence.\n"
            "Completion Date: the next is measured from when the last one was actually completed."
        ),
    )
    lead_time_days = Integer(
        default=lambda self: self._default_lead_time_days(),
        description="Lead Time (days)",
        hint="Generate the request this many days before it is due.",
    )

    meter_interval = Float(
        default=0.0,
        description="Meter Interval",
        hint="Generate a service every N meter units (e.g. every 500 Hours).",
    )

    company = ManyToOne(
        "Company",
        related_name="maintenance_plans",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        required=True,
    )

    lines = OneToMany(
        "MaintenancePlanLine",
        related_name="plan",
        description="Equipment",
        clone=True,
        searchable=True,
    )
    unit_count = Integer(
        default=0,
        description="Units",
        aggregate=Count("lines"),
        store=False,
    )
    earliest_due_date = Date(
        description="Next Due",
        aggregate=Min("lines__next_due_date"),
        store=False,
    )


    async def _default_lead_time_days(self):
        """A new plan starts from the Preventive Lead Time setting (Maintenance → Setup)."""
        value = await get_model("Configuration").get_config("maintenance_preventive_lead_days")
        return value if value is not None else 7

    # ------------------------------------------------------------------ lifecycle
    async def update(cls, records, **vals):
        """Switching a plan's trigger gives units the starting point the new trigger reads.

        A unit added to a Meter plan has no due date, and one added to a Calendar plan may have
        no meter baseline. Left blank, a plan switched to Calendar would never raise a request
        for those units (nothing is due), and one switched to Meter would measure them from
        zero (due at once). Fill only what is blank — a date or baseline someone set stays.
        """
        result = await super().update(records, **vals)
        if "trigger" in vals:
            Line = get_model("MaintenancePlanLine")
            plan_ids = [record.id for record in records]
            lines = await Line.filter(Q(plan__in=plan_ids)).prefetch_related("plan", "equipment").all()
            for line in lines:
                if line.plan.trigger == "Calendar" and line.next_due_date is None:
                    today = await company_today(line.company_id)
                    await line.update(next_due_date=next_date(today, line.plan.interval_count, line.plan.interval_unit))
                elif line.plan.trigger == "Meter" and line.last_meter_service is None:
                    await line.update(last_meter_service=line.equipment.meter_reading)
        return result

    async def run_preventive_scheduling(cls):
        """Cron: scan every unit on an active plan and materialise any preventive request now
        due, then advance that unit's schedule. Idempotent — never stacks a second open
        request for the same unit. The sweep reads the page in a fixed number of queries
        (the lines with their plans and equipment, and one grouped count of open requests);
        only a unit that is actually due costs a write. A misconfigured unit cannot stall the
        whole run."""
        Line = get_model("MaintenancePlanLine")
        Request = get_model("MaintenanceRequest")
        lines = (
            await Line.filter(Q(plan__active=True))
            .prefetch_related("plan", "equipment")
            .order_by("id ASC")
            .all()
        )
        if not lines:
            return 0

        ids = [line.id for line in lines]
        busy = {
            row["plan_line__id"]
            for row in await Request.filter(Q(plan_line__in=ids), stage__is_done__eq=False)
            .order_by()
            .annotate(open_count=Count())
            .group_by("plan_line__id")
            .all()
            if row.get("open_count")
        }

        generated = 0
        for line in lines:
            # Idempotency: one open preventive request per unit at a time.
            if line.id in busy:
                continue
            today = await company_today(line.company_id)  # what is due is the unit's company's call
            # A misconfigured unit must not stall the whole sweep — but it must not vanish
            # either. A savepoint per unit (a request created and then a raise leaves nothing
            # behind, and a database error cannot poison the units after it), and the failure
            # is written on the equipment, where whoever looks after it will see it.
            try:
                async with savepoint():
                    due = due_service(line, today)
                    if due is None:
                        continue
                    scheduled, meter_value = due
                    await create_preventive_request(line, scheduled=scheduled, meter_value=meter_value)
                    await advance_schedule(line, today, meter_value)
                generated += 1
            except Exception as exc:
                _logger.exception("Preventive scheduling failed for plan line %s", line.id)
                await _note_scheduling_failure(line, exc)
        return generated


# Page-level helpers for the sweep. Module functions taking a line, not methods: they read the
# line's already-fetched plan and equipment and must never re-query per unit.


def due_service(line, today):
    """`(scheduled, meter_value)` when this unit's next service is due, else None.

    Archived or scrapped equipment is skipped: no new preventive work for retired assets. The
    `active` check is explicit — a M2O fetch resolves an archived target (it does not read as
    None), so relying on None would silently keep generating."""
    plan = line.plan
    equipment = line.equipment
    if not plan or not equipment or not equipment.active or equipment.state == "Scrapped":
        return None
    if plan.trigger == "Calendar":
        if line.next_due_date and today >= line.next_due_date - timedelta(days=plan.lead_time_days or 0):
            return line.next_due_date, None
        return None
    # Meter — measured against THIS unit's baseline, never another unit's.
    if plan.meter_interval and plan.meter_interval > 0:
        meter_value = equipment.meter_reading
        if meter_value >= meter_due_at(line.last_meter_service, plan.meter_interval):
            return today, meter_value
    return None


async def create_preventive_request(line, scheduled=None, meter_value=None):
    """Raise the preventive request for one unit, stamped with the plan's routine."""
    plan = line.plan
    equipment = line.equipment
    # scheduled_date is a Datetime — anchor a plan's due date at 09:00.
    if scheduled is not None and not isinstance(scheduled, datetime):
        scheduled = datetime.combine(scheduled, time(9, 0))
    return await get_model("MaintenanceRequest").create(
        [{
            "name": plan.name,
            "equipment": equipment.id,
            "maintenance_type": "Preventive",
            "team": plan.team_id,
            "technician": plan.technician_id,
            "priority": plan.priority,
            "duration": plan.duration,
            "instructions": plan.instructions,
            "plan": plan.id,
            "plan_line": line.id,
            "scheduled_date": scheduled,
            "meter_at_request": meter_value if meter_value is not None else (equipment.meter_reading),
        }]
    )


async def advance_schedule(line, today, meter_value):
    """Move this unit's cursor to its next cycle."""
    plan = line.plan
    if plan.trigger == "Calendar":
        base = line.next_due_date or today
        await line.update(next_due_date=next_date(base, plan.interval_count, plan.interval_unit))
    else:
        await line.update(
            last_meter_service=meter_value if meter_value is not None else (line.equipment.meter_reading)
        )


async def _note_scheduling_failure(line, error):
    """Say on the equipment that its preventive service could not be scheduled, and why.

    Once per distinct reason: the sweep runs daily, and a unit that keeps failing for the same
    cause should carry one note, not one a day."""
    equipment = line.equipment
    if not equipment:
        return
    body = t(
        "Preventive maintenance from {plan} could not be scheduled: {error}",
        plan=line.plan.name if line.plan else "?", error=str(error)[:300],
    )
    Message = get_model("Message")
    last = await Message.filter(
        model="Equipment", document=equipment.id, message_type="Note"
    ).order_by("id DESC").first()
    if last and last.content == body:
        return
    await Message.create_message(
        body=body,
        subject=t("Preventive maintenance not scheduled"),
        author=None,
        message_type="Note",
        model="Equipment",
        document=equipment.id,
        contacts=[],
        attachments=[],
    )
