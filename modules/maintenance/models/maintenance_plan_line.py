# SPDX-License-Identifier: Apache-2.0

from fullfinity.engine.action_builder import get_action
from fullfinity.engine.base import *

from ._recurrence import meter_due_at, next_date


def _rid(value):
    """The id of a relational value that may arrive as a record or as an id."""
    return value.id if isinstance(value, Model) else value


def initial_due_date(plan, today):
    """When a unit newly put on a plan is first due.

    A Calendar unit is first due one interval out: nothing says when it was last serviced, so
    it starts the cadence today. A Meter unit has no due DATE at all — its trigger is the
    meter, read against its own baseline — so it gets none, and every "next due" surface stays
    blank for it instead of showing a date nothing acts on. Read by the line's
    `compute_schedule_start`, the one answer for the form and every other path.
    """
    if plan is None or plan.trigger != "Calendar":
        return None
    return next_date(today, plan.interval_count, plan.interval_unit)


class MaintenancePlanLine(Model):
    """One piece of equipment on a preventive plan, with its OWN schedule.

    The plan is the routine (what to do, how often, who does it); the line is where one unit
    stands in it: when its next calendar service is due, and the meter reading at its last
    service. Units on one plan therefore keep independent cadences — staggered due dates,
    each meter measured against its own baseline — and a request completed on one unit
    re-anchors that unit alone.
    """

    _verbose_name = "Maintenance Plan Line"
    _name_field = "equipment"
    _order_by = ["next_due_date ASC", "id ASC"]
    _unique_together = [("plan", "equipment")]

    plan = ManyToOne(
        "MaintenancePlan",
        related_name="lines",
        required=True,
        description="Plan",
        on_delete="CASCADE",
    )
    # CASCADE, deliberately: a line is configuration ABOUT the asset and means nothing without
    # it. Retiring an asset never reaches this — scrapping or archiving keeps the row (and the
    # scheduler skips it, so a reinstated unit resumes where it stood), and an asset with any
    # maintenance history cannot be deleted at all (requests hold it with RESTRICT). Only a
    # unit registered by mistake, with no history, is ever deleted — and its schedule goes too.
    equipment = ManyToOne(
        "Equipment",
        related_name="plan_lines",
        required=True,
        description="Equipment",
        on_delete="CASCADE",
    )
    # Where a unit newly put on a plan starts (`compute_schedule_start`), on every path; the
    # scheduler and completed requests move them on from there, and a user may set either.
    next_due_date = Date(
        description="Next Due",
        hint="When this unit's next calendar service is due. Set it per unit to stagger them.",
        calculate="compute_schedule_start",
        store=True,
        readonly=False,
    )
    last_meter_service = Float(
        nullable=True,  # blank until the first service: a baseline of 0 would fall due at once
        description="Meter at Last Service",
        hint="This unit's meter reading at its last service; the next is due one meter interval later.",
        calculate="compute_schedule_start",
        store=True,
        readonly=False,
    )
    # Where a Meter unit stands, beside where it is due: a usage-based unit has no due DATE,
    # so without these its line says only when it was last serviced, never when it is next.
    meter_due_at = Float(
        nullable=True,  # blank, not 0, for a Calendar unit: it is due on a date, not a reading
        calculate="compute_meter_due_at",
        store=False,
        suffix_field="equipment__meter_unit",
        description="Due at Meter",
        hint="The meter reading at which this unit's next service falls due.",
    )
    current_meter = Float(
        related_field="equipment__meter_reading",
        store=False,
        suffix_field="equipment__meter_unit",
        description="Current Meter",
    )
    trigger = Selection(
        choices=["Calendar", "Meter"],
        related_field="plan__trigger",
        store=False,
        description="Trigger",
    )
    last_request = ManyToOne(
        "MaintenanceRequest",
        related_name="plan_line_last_for",
        store=False,
        calculate="compute_last_request",
        on_delete="SET NULL",
        description="Last Request",
    )
    # A line belongs to its plan's company — never the creating user's, which could disagree
    # with the very plan it sits on.
    company = ManyToOne(
        "Company",
        related_name="maintenance_plan_lines",
        description="Company",
        on_delete="CASCADE",
        related_field="plan__company",
    )

    # ------------------------------------------------------------------ computed
    @Model.calculate("last_meter_service", "plan", "plan__trigger", "plan__meter_interval")
    async def compute_meter_due_at(self):
        """Baseline plus the plan's interval, for Meter units — one fetch of the plans for
        the whole page."""
        for record in self:
            plan = record.plan
            record.meter_due_at = (
                meter_due_at(record.last_meter_service, plan.meter_interval)
                if plan and plan.trigger == "Meter"
                else None
            )

    @Model.calculate()
    async def compute_last_request(self):
        """The most recent request raised for each unit — two queries for the whole page
        (the latest id per line, then those requests), never one per row."""
        records = [record for record in self]
        for record in records:
            record.last_request = None
        ids = [record.id for record in records if isinstance(record.id, int)]
        if not ids:
            return
        Request = get_model("MaintenanceRequest")
        rows = (
            await Request.filter(Q(plan_line__in=ids))
            .order_by()
            .annotate(last_id=Max("id"))
            .group_by("plan_line__id")
            .all()
        )
        latest = {row["plan_line__id"]: row.get("last_id") for row in rows if row.get("last_id")}
        if not latest:
            return
        requests = {r.id: r for r in await Request.filter(id__in=list(latest.values())).all()}
        for record in records:
            record.last_request = requests.get(latest.get(record.id))

    # ------------------------------------------------------------------ schedule start
    @Model.calculate("equipment", "plan")
    async def compute_schedule_start(self):
        """Start a unit's schedule: first due one interval out on a Calendar plan, and a
        Meter baseline at the unit's current reading — so a unit already far past one
        interval of use is not serviced the moment it is added.

        The one answer for the form, the API and an import (it used to be a form effect with
        a copy in `create`). A value the caller gives stands; only putting the line on
        another plan or unit starts it again. A line missing either keeps what it holds.
        """
        await self.fetch_related("plan", "equipment")
        for line in self:
            plan, unit = line.plan, line.equipment
            if plan is None or unit is None:
                line.next_due_date = line.next_due_date
                line.last_meter_service = line.last_meter_service
                continue
            line.next_due_date = initial_due_date(plan, await company_today(line.company_id))
            line.last_meter_service = (
                unit.meter_reading if plan.trigger == "Meter" else line.last_meter_service
            )

    # ------------------------------------------------------------------ lifecycle
    async def create(cls, records):
        """Refuse a unit already on the plan with a message naming it. (Where the unit's
        schedule starts is `compute_schedule_start`.)"""
        for vals in records:
            # A blank handed in is "no value", not an answer: derive it.
            for name in ("next_due_date", "last_meter_service"):
                if name in vals and vals[name] is None:
                    vals.pop(name)
        await cls._check_unique_units(
            [(_rid(vals.get("plan")), _rid(vals.get("equipment"))) for vals in records], exclude_ids=[]
        )
        return await super().create(records)

    async def update(cls, records, **vals):
        if "plan" in vals or "equipment" in vals:
            pairs = [
                (
                    _rid(vals["plan"]) if "plan" in vals else record.plan_id,
                    _rid(vals["equipment"]) if "equipment" in vals else record.equipment_id,
                )
                for record in records
            ]
            await cls._check_unique_units(pairs, exclude_ids=[record.id for record in records])
        return await super().update(records, **vals)

    async def _check_unique_units(cls, pairs, exclude_ids):
        """One unit per plan. The database constraint is the guarantee; this is the message —
        naming the equipment, which a raw constraint error cannot."""
        pairs = [(p, e) for p, e in pairs if p and e]
        if not pairs:
            return
        seen = set()
        clashes = []
        for pair in pairs:
            if pair in seen:
                clashes.append(pair)
            seen.add(pair)
        plan_ids = list({p for p, _ in pairs})
        equipment_ids = list({e for _, e in pairs})
        query = cls.filter(Q(plan__in=plan_ids) & Q(equipment__in=equipment_ids))
        if exclude_ids:
            query = query.filter(Q(id__nin=exclude_ids))
        for line in await query.all():
            if (line.plan_id, line.equipment_id) in seen:
                clashes.append((line.plan_id, line.equipment_id))
        if not clashes:
            return
        names = [
            e.name
            for e in await get_model("Equipment")
            .filter(id__in=list({e for _, e in clashes}))
            .include_archived()
            .order_by("name ASC")
            .all()
        ]
        raise ValidationError(
            t_plural(
                "{equipment} is already on this plan; each unit keeps one schedule per plan.",
                "{equipment} are already on this plan; each unit keeps one schedule per plan.",
                count=len(names),
                equipment=summarize_list(names),
            )
        )

    # --------------------------------------------------------------------- actions
    async def action_open_plan(self):
        """Open the plan this unit is scheduled on."""
        return await get_action(identifier="maintenance_plan_action", model="MaintenancePlan", record_id=self.plan_id)

    async def on_request_completed(self, request):
        """A request this unit's schedule raised was completed. On a Calendar plan that recurs
        from the completion date, the next due date follows the actual close — for this unit
        only; every other unit on the plan keeps its own cadence."""
        await self.fetch_related("plan")
        plan = self.plan
        if not plan or plan.trigger != "Calendar" or plan.repeat_from != "Completion Date":
            return
        base = request.close_date or await company_today(request.company_id)
        await self.update(next_due_date=next_date(base, plan.interval_count, plan.interval_unit))
