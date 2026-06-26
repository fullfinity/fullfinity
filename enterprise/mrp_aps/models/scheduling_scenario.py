from datetime import datetime, timedelta

from fullfinity.engine.base import *

from ..services.aps import order_jobs

# Work orders that can still be (re)scheduled.
_SCHEDULABLE_WO_STATES = ["Pending", "Ready"]

# Proposal-Gantt bar colour per change kind (read via display_mode: color).
_SHIFT_BAR_COLORS = {
    "New": "var(--mantine-color-blue-6)",
    "Unchanged": "var(--mantine-color-gray-6)",
    "Earlier": "var(--mantine-color-teal-7)",
    "Later": "var(--mantine-color-orange-7)",
}


def _humanize_minutes(total_min):
    """Plain-language duration ('2d 4h', '45m') from minutes — raw makespan/lateness
    numbers are unreadable on the form."""
    total_min = int(round(total_min or 0))
    if total_min <= 0:
        return "0h"
    d, rem = divmod(total_min, 1440)
    h, m = divmod(rem, 60)
    parts = []
    if d:
        parts.append(f"{d}d")
    if h:
        parts.append(f"{h}h")
    if m and not d:
        parts.append(f"{m}m")
    return " ".join(parts) or "0h"


class SchedulingScenario(Model):
    """A named what-if finite-capacity schedule. ``action_solve`` globally
    re-sequences confirmed manufacturing orders across shared work centers
    (heuristic, or the optional CP-SAT backend) and writes the proposed times to
    scenario lines — never to the work orders. ``action_apply_schedule`` is the one
    explicit human action that commits the proposal to the work orders.

    The base greedy scheduler is left untouched; this is a separate, opt-in tool."""

    _verbose_name = "Scheduling Scenario"
    _name_field = "name"
    _track = True
    _order_by = ["id DESC"]

    name = Char(max_length=50, default="New", readonly=True, description="Reference")
    # User-facing label so a planner can tell scenarios apart ("Rush replan",
    # "Weekend run") — the auto name (APS/00001) stays the technical id.
    reference = Char(max_length=100, required=True, description="Name", hint="A short name so you can tell scenarios apart.")
    state = Selection(choices=["Draft", "Solved", "Applied"], default="Draft", description="Status")

    frozen_window_days = Integer(
        default=0,
        description="Frozen Window (days)",
        hint="Work orders already scheduled to start within this many days are kept in place.",
    )

    solver_used = Selection(
        choices=["Heuristic", "CP-SAT"], readonly=True, description="Method",
    )
    total_lateness = Float(default=0.0, readonly=True, description="Total Lateness (min)")
    makespan_hours = Float(default=0.0, readonly=True, description="Makespan (h)")
    scheduled_count = Integer(default=0, readonly=True, description="Work Orders")

    # Plain-language versions of the raw metrics for the form (the minute/hour
    # floats are unreadable). Recomputed whenever a solve updates the metrics.
    makespan_label = Char(
        max_length=32, calculate="compute_summary", store=True, description="Schedule Length",
    )
    lateness_label = Char(
        max_length=32, calculate="compute_summary", store=True, description="Total Lateness",
    )

    @Model.calculate("makespan_hours", "total_lateness")
    async def compute_summary(self):
        for rec in self:
            rec.makespan_label = _humanize_minutes((rec.makespan_hours or 0) * 60)
            rec.lateness_label = (
                "On time" if (rec.total_lateness or 0) <= 0
                else f"{_humanize_minutes(rec.total_lateness)} late"
            )

    lines = OneToMany("SchedulingScenarioLine", related_name="scenario", description="Proposed Schedule")
    company = ManyToOne(
        "Company",
        related_name="scheduling_scenarios",
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
    )

    async def create(cls, records):
        result = await super().create(records)
        for scenario in result:
            if not scenario.name or scenario.name == "New":
                await scenario.update(name=f"APS/{str(scenario.id).zfill(5)}")
        return result

    async def action_draft(self):
        Line = get_model("SchedulingScenarioLine")
        await Line.filter(scenario=self.id).delete()
        await self.update(
            state="Draft", solver_used=None, total_lateness=0.0, makespan_hours=0.0, scheduled_count=0,
        )

    async def action_solve(self):
        """Build a leveled proposal across confirmed MOs and store it on the lines."""
        MO = get_model("ManufacturingOrder")
        Line = get_model("SchedulingScenarioLine")

        await Line.filter(scenario=self.id).delete()

        jobs = []
        job_map = {}
        for mo in await MO.filter(state="Confirmed").all():
            await mo.fetch_related("work_orders")
            wos = sorted(
                [w for w in (mo.work_orders or []) if w.state in _SCHEDULABLE_WO_STATES],
                key=lambda w: w.sequence,
            )
            if not wos:
                continue
            total = sum((w.expected_duration or 0) for w in wos)
            jobs.append({"mo_id": mo.id, "priority": mo.priority or 0, "due": mo.scheduled_end, "total_minutes": total})
            job_map[mo.id] = (mo, wos)

        if not jobs:
            await self.update(state="Solved", solver_used="Heuristic",
                              total_lateness=0.0, makespan_hours=0.0, scheduled_count=0)
            return {"type": "reload"}

        order, solver_used = order_jobs(jobs, use_solver=True, time_limit_s=10)

        now = datetime.now()
        frozen_days = self.frozen_window_days or 0
        frozen_until = now + timedelta(days=frozen_days)
        wc_free = {}            # work_center_id -> next free datetime (load leveling)
        line_vals = []
        all_starts, all_ends = [], []
        total_lateness = 0.0

        for mo_id in order:
            mo, wos = job_map[mo_id]
            mo_cursor = max(now, mo.scheduled_start or now)   # release + operation precedence
            last_end = None
            for wo in wos:
                await wo.fetch_related("work_center")
                wc = wo.work_center
                if not wc:
                    continue
                eff = (wc.time_efficiency or 100.0) / 100.0
                dur = (wo.expected_duration or 0) / eff if eff > 0 else (wo.expected_duration or 0)

                if frozen_days and wo.scheduled_start and wo.scheduled_start < frozen_until:
                    # Frozen: leave it where it is, but still consume the work center.
                    slot_start = wo.scheduled_start
                    slot_end = wo.scheduled_end or (slot_start + timedelta(minutes=dur))
                else:
                    earliest = max(mo_cursor, wc_free.get(wc.id, now))
                    slot = await wc.find_next_available_slot(after_dt=earliest, duration_minutes=dur)
                    if slot:
                        slot_start, slot_end, _shift = slot
                    else:
                        slot_start, slot_end = earliest, earliest + timedelta(minutes=dur)

                wc_free[wc.id] = slot_end
                mo_cursor = slot_end
                last_end = slot_end
                all_starts.append(slot_start)
                all_ends.append(slot_end)

                shift = None
                if wo.scheduled_start:
                    shift = round((slot_start - wo.scheduled_start).total_seconds() / 60.0, 1)
                line_vals.append({
                    "scenario": self.id,
                    "work_order": wo.id,
                    "current_start": wo.scheduled_start,
                    "current_end": wo.scheduled_end,
                    "proposed_start": slot_start,
                    "proposed_end": slot_end,
                    "shift_minutes": shift,
                })

            if last_end and mo.scheduled_end:
                late = (last_end - mo.scheduled_end).total_seconds() / 60.0
                if late > 0:
                    total_lateness += late

        if line_vals:
            await Line.create(line_vals)

        makespan_hours = 0.0
        if all_starts and all_ends:
            makespan_hours = (max(all_ends) - min(all_starts)).total_seconds() / 3600.0

        await self.update(
            state="Solved", solver_used=solver_used,
            total_lateness=round(total_lateness, 1), makespan_hours=round(makespan_hours, 2),
            scheduled_count=len(line_vals),
        )
        return {"type": "reload"}

    async def action_apply_schedule(self):
        """Commit the proposed times to the work orders (the one explicit action)."""
        if self.state != "Solved":
            raise UserError("Solve the scenario before applying it.")
        await self.fetch_related("lines")
        for line in self.lines or []:
            await line.fetch_related("work_order")
            wo = line.work_order
            if not wo or wo.state in ("Done", "Cancelled"):
                continue
            await wo.update(scheduled_start=line.proposed_start, scheduled_end=line.proposed_end)
        await self.update(state="Applied")
        return {"type": "reload"}

    async def action_review_schedule(self):
        """Open the proposal on a full Gantt view, scoped to this scenario's lines
        (the right shape for a timeline — a real view, not a form widget)."""
        if self.state == "Draft":
            raise UserError("Optimize the scenario first to generate a proposal.")
        return await get_action(
            identifier="scheduling_line_gantt_action",
            global_filter=f"Q(scenario__eq={self.id})",
            ctx={"default_scenario": self.id},
        )


class SchedulingScenarioLine(Model):
    """One work order's proposed placement within a scenario — kept separate from
    the work order so a scenario can be reviewed and compared before being applied."""

    _verbose_name = "Scheduling Scenario Line"
    _order_by = ["proposed_start ASC", "id ASC"]

    scenario = ManyToOne(
        "SchedulingScenario", related_name="lines", required=True, on_delete="CASCADE", description="Scenario",
    )
    work_order = ManyToOne(
        "WorkOrder", related_name="scenario_lines", on_delete="SET NULL", description="Work Order",
    )
    wo_name = Char(
        max_length=255, description="Work Order", related_field="work_order__name", store=False,
    )
    manufacturing_order = ManyToOne(
        "ManufacturingOrder", related_name="scenario_lines", on_delete="SET NULL",
        description="Manufacturing Order", related_field="work_order__manufacturing_order", store=False,
    )
    work_center = ManyToOne(
        "WorkCenter", related_name="scenario_lines", on_delete="SET NULL",
        description="Work Center", related_field="work_order__work_center", store=False,
    )
    # Operation order within the MO — drives the proposal Gantt's finish-to-start
    # arrows (chained within manufacturing_order).
    sequence = Integer(description="Sequence", related_field="work_order__sequence", store=False)
    current_start = Datetime(description="Current Start")
    current_end = Datetime(description="Current End")
    proposed_start = Datetime(description="Proposed Start")
    proposed_end = Datetime(description="Proposed End")
    shift_minutes = Float(description="Shift (min)", hint="How far the proposal moves this work order.")

    # Human-readable change, derived from shift_minutes — raw minutes are unreadable
    # in the proposal table. `shift_state` drives a coloured badge; `shift_label`
    # spells out the magnitude/direction.
    shift_state = Selection(
        choices=["New", "Unchanged", "Earlier", "Later"],
        default="Unchanged",
        calculate="compute_shift",
        store=True,
        description="Change",
    )
    shift_label = Char(
        max_length=32, calculate="compute_shift", store=True, description="Moved",
    )
    # Bar colour for the proposal Gantt — keyed off the change so moved work stands
    # out (the Gantt reads this via display_mode: color).
    bar_color = Char(max_length=40, calculate="compute_shift", store=True)

    @Model.calculate("current_start", "shift_minutes")
    async def compute_shift(self):
        for rec in self:
            m = rec.shift_minutes or 0.0
            if rec.current_start is None:
                rec.shift_state, rec.shift_label = "New", "Newly scheduled"
            elif abs(m) < 1:
                rec.shift_state, rec.shift_label = "Unchanged", "Unchanged"
            else:
                later = m > 0
                d, rem = divmod(int(abs(m)), 1440)
                h, mm = divmod(rem, 60)
                parts = []
                if d:
                    parts.append(f"{d}d")
                if h:
                    parts.append(f"{h}h")
                if not parts and mm:
                    parts.append(f"{mm}m")
                mag = " ".join(parts) or "<1m"
                rec.shift_state = "Later" if later else "Earlier"
                rec.shift_label = f"{mag} {'later' if later else 'earlier'}"
            rec.bar_color = _SHIFT_BAR_COLORS.get(rec.shift_state, "var(--mantine-color-gray-6)")
