# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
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
    # An applied scenario is the record of what was pushed onto the work orders; changing its
    # placement settings afterwards would describe a schedule nobody applied. Discard Proposal
    # (action_draft) is the way to plan again — it clears the solve metrics in the same write,
    # judged against Applied, so those fields stay writable. The name is only a label.
    _controlled_edits = [
        {
            # Not the lines: they are the proposal, and discarding an applied one (back to
            # Draft, to plan again) deletes them.
            "rows": False,
            "id": "applied",
            "condition": "Q(state='Applied')",
            "exclusions": [
                "state", "reference", "solver_used", "total_lateness", "makespan_hours",
                "scheduled_count",
            ],
            "message": "This schedule has been applied to the work orders. Discard the "
                       "proposal to plan again.",
        },
    ]

    name = Char(max_length=50, default="New", readonly=True, description="Reference")
    # User-facing label so a planner can tell scenarios apart ("Rush replan",
    # "Weekend run") — the auto name (APS-00001) stays the technical id.
    reference = Char(max_length=100, required=True, description="Name", hint="A short name so you can tell scenarios apart.")
    state = Selection(choices=["Draft", "Solved", "Applied"], default="Draft", description="Status")

    direction = Selection(
        choices=["As Soon As Possible", "Just In Time"],
        default="As Soon As Possible",
        description="Placement",
        hint="As Soon As Possible fills the earliest free capacity. Just In Time works "
             "back from each order's deadline so production finishes shortly before the "
             "goods are needed, rather than sitting finished on the floor.",
    )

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
            rec.makespan_label = _humanize_minutes(rec.makespan_hours * 60)
            rec.lateness_label = (
                "On time" if (rec.total_lateness) <= 0
                else f"{_humanize_minutes(rec.total_lateness)} late"
            )

    # The solver's output — never typed in. `readonly` drops "Add an item" and row delete
    # from every form that embeds it; the way to change a proposal is to Optimize again.
    lines = OneToMany("SchedulingScenarioLine", related_name="scenario", description="Proposed Schedule", readonly=True)
    company = ManyToOne(
        "Company",
        related_name="scheduling_scenarios",
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
        required=True,
    )

    async def create(cls, records):
        result = await super().create(records)
        for scenario in result:
            if not scenario.name or scenario.name == "New":
                await scenario.update(name=f"APS-{str(scenario.id).zfill(5)}")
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
            open_wos = [w for w in (mo.work_orders or []) if w.state != "Cancelled"]
            graph = await MO.routing_graph(open_wos)
            wos = MO.topological_order(
                [w for w in open_wos if w.state in _SCHEDULABLE_WO_STATES], graph
            )
            if not wos:
                continue

            # What the solver needs to see the shop as a shop: every operation, the
            # machine it needs, how many of that machine exist, and what it waits for.
            schedulable_ids = {w.id for w in wos}
            operations = []
            for wo in wos:
                await wo.fetch_related("work_center")
                work_center = wo.work_center
                efficiency = ((work_center.time_efficiency or 100.0) / 100.0) if work_center else 1.0
                minutes = wo.expected_duration
                operations.append({
                    "key": wo.id,
                    "machine": work_center.id if work_center else None,
                    "machine_capacity": int(work_center.capacity or 1) if work_center else 1,
                    "minutes": minutes / efficiency if efficiency > 0 else minutes,
                    "predecessors": [
                        p for p in graph.get(wo.id, ()) if p in schedulable_ids
                    ],
                })

            total = sum(w.expected_duration for w in wos)
            jobs.append({
                "mo_id": mo.id,
                "priority": mo.priority or 0,
                # What the order OWES, not what it currently plans to do. `scheduled_end`
                # is derived from the order's own start plus its work content, so it moves
                # whenever the schedule moves — minimising lateness against it was close to
                # measuring against itself. The deadline is fixed by the demand that raised
                # the order; the derived end is only the fallback for an order raised by
                # hand, which owes nobody a date.
                "due": mo.date_deadline or mo.scheduled_end,
                "total_minutes": total,
                "operations": operations,
            })
            job_map[mo.id] = (mo, wos, graph)

        if not jobs:
            await self.update(state="Solved", solver_used="Heuristic",
                              total_lateness=0.0, makespan_hours=0.0, scheduled_count=0)
            return {"type": "reload"}

        order, solver_used = order_jobs(jobs, use_solver=True, time_limit_s=10)

        now = utc_now()
        all_scheduled_ids = {
            wo.id for _mo, wos, _graph in job_map.values() for wo in wos
        }
        frozen_days = self.frozen_window_days
        frozen_until = now + timedelta(days=frozen_days)
        WorkSchedule = get_model("WorkSchedule")
        WorkCenter = get_model("WorkCenter")

        # Occupancy of the PROPOSAL, not of the live schedule: nothing here is written
        # to the work orders, so the bookings a work centre reports are the schedule
        # this scenario is trying to replace. One list of busy bands per centre, and a
        # centre with several units is free until every one of them is taken.
        proposed_bands = {}
        line_vals = []
        all_starts, all_ends = [], []
        total_lateness = 0.0

        just_in_time = self.direction == "Just In Time"

        for mo_id in order:
            mo, wos, graph = job_map[mo_id]
            release = max(now, mo.scheduled_start or now)
            finished_at = {}
            for wo in (await _order_work_orders(mo)):
                if wo.state not in _SCHEDULABLE_WO_STATES and wo.scheduled_end:
                    finished_at[wo.id] = wo.scheduled_end
            last_end = None

            # Just In Time places the routing from the DEADLINE backwards — the last
            # operation finishing just before the goods are owed, everything before it
            # ending when the operation it feeds begins. An order with no deadline owes
            # nobody a date, so there is nothing to work back from and it is placed the
            # ordinary way.
            #
            # Placement can run out of room: work back far enough and the start lands in
            # the past, which is not a schedule anybody can run. That order is already
            # late, and the honest answer is the same one procurement gives — start
            # immediately — so it falls back to placing forwards rather than proposing
            # dates that have been and gone.
            if just_in_time and mo.date_deadline:
                placed = await self._place_backward(
                    mo, wos, graph, now,
                    proposed_bands=proposed_bands,
                    ignore_ids=all_scheduled_ids,
                    frozen_days=frozen_days,
                    frozen_until=frozen_until,
                )
                if placed is not None:
                    for wo, slot_start, slot_end in placed:
                        proposed_bands.setdefault(wo.work_center_id, []).append(
                            [slot_start, slot_end]
                        )
                        finished_at[wo.id] = slot_end
                        last_end = (
                            slot_end if last_end is None or slot_end > last_end else last_end
                        )
                        all_starts.append(slot_start)
                        all_ends.append(slot_end)
                        line_vals.append(_line_vals(self.id, wo, slot_start, slot_end))
                    if last_end and (mo.date_deadline or mo.scheduled_end):
                        due = mo.date_deadline or mo.scheduled_end
                        late = (last_end - due).total_seconds() / 60.0
                        if late > 0:
                            total_lateness += late
                    continue

            for wo in wos:
                await wo.fetch_related("work_center")
                wc = wo.work_center
                if not wc:
                    continue
                eff = (wc.time_efficiency or 100.0) / 100.0
                dur = wo.expected_duration / eff if eff > 0 else (wo.expected_duration)

                # Everything feeding this operation has to be finished first — on a
                # branching routing that is the latest of several, not "the one before".
                earliest = release
                for predecessor_id in graph.get(wo.id, ()):
                    predecessor_end = finished_at.get(predecessor_id)
                    if predecessor_end and predecessor_end > earliest:
                        earliest = predecessor_end

                if frozen_days and wo.scheduled_start and wo.scheduled_start < frozen_until:
                    # Frozen: leave it where it is, but still consume the work center.
                    slot_start = wo.scheduled_start
                    slot_end = wo.scheduled_end or (slot_start + timedelta(minutes=dur))
                else:
                    busy = WorkSchedule.saturated_bands(
                        proposed_bands.get(wc.id, []), wc.capacity
                    )
                    earliest = WorkCenter.first_gap_after(busy, earliest, dur)
                    slot = await wc.find_next_available_slot(
                        after_dt=earliest,
                        duration_minutes=dur,
                        # Every operation this scenario places is being re-decided, so
                        # its live booking says nothing about where it should go.
                        ignore_work_order_ids=all_scheduled_ids,
                    )
                    if slot:
                        slot_start, slot_end, _shift = slot
                    else:
                        slot_start, slot_end = earliest, earliest + timedelta(minutes=dur)

                proposed_bands.setdefault(wc.id, []).append([slot_start, slot_end])
                finished_at[wo.id] = slot_end
                last_end = slot_end if last_end is None or slot_end > last_end else last_end
                all_starts.append(slot_start)
                all_ends.append(slot_end)

                line_vals.append(_line_vals(self.id, wo, slot_start, slot_end))

            # Lateness is measured against what the order OWES. `scheduled_end` is only
            # the fallback for an order raised by hand, which owes nobody a date — it is
            # derived from the order's own start, so measuring against it asks whether the
            # plan matches itself.
            due = mo.date_deadline or mo.scheduled_end
            if last_end and due:
                late = (last_end - due).total_seconds() / 60.0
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

    async def _place_backward(self, mo, wos, graph, now, proposed_bands, ignore_ids,
                              frozen_days, frozen_until):
        """Place one order's routing back from its deadline.

        Returns `[(work_order, start, end), ...]`, or None when the routing will not fit
        in the time left — the caller then places it forwards, because an order that
        cannot be made just in time is simply late and should start now.

        The walk is the mirror of the forward one. Successors are placed first, and each
        operation must FINISH by the earliest start among the operations it feeds; the
        last operations in the routing finish by the order's deadline. On a branching
        routing that "earliest of several" matters as much as the forward "latest of
        several" does: an operation feeding two others has to be done before the sooner
        of them starts, not the later.
        """
        WorkSchedule = get_model("WorkSchedule")
        WorkCenter = get_model("WorkCenter")

        successors = {}
        for work_order_id, predecessor_ids in graph.items():
            for predecessor_id in predecessor_ids:
                successors.setdefault(predecessor_id, []).append(work_order_id)

        schedulable = {wo.id for wo in wos}
        starts = {}
        placed = []

        # Successors first: reversing the forward order is exactly the order in which
        # every operation's dependants are already decided.
        for wo in reversed(wos):
            await wo.fetch_related("work_center")
            work_center = wo.work_center
            if not work_center:
                continue
            efficiency = (work_center.time_efficiency or 100.0) / 100.0
            duration = wo.expected_duration
            duration = duration / efficiency if efficiency > 0 else duration

            if frozen_days and wo.scheduled_start and wo.scheduled_start < frozen_until:
                # Frozen work is not re-decided in either direction — it stays where it
                # is and still occupies its work centre.
                slot_start = wo.scheduled_start
                slot_end = wo.scheduled_end or (slot_start + timedelta(minutes=duration))
            else:
                finish_by = mo.date_deadline
                for successor_id in successors.get(wo.id, ()):
                    if successor_id in schedulable and successor_id in starts:
                        if starts[successor_id] < finish_by:
                            finish_by = starts[successor_id]

                busy = WorkSchedule.saturated_bands(
                    proposed_bands.get(work_center.id, []), work_center.capacity
                )
                finish_by = WorkCenter.last_gap_before(busy, finish_by, duration)
                slot = await work_center.schedule_backward(
                    deadline_dt=finish_by,
                    duration_minutes=duration,
                    ignore_work_order_ids=ignore_ids,
                )
                if slot:
                    slot_start, slot_end, _shift = slot
                else:
                    slot_end = finish_by
                    slot_start = finish_by - timedelta(minutes=duration)

            if slot_start < now:
                return None  # no room left; the caller places it forwards instead

            starts[wo.id] = slot_start
            placed.append((wo, slot_start, slot_end))

        placed.reverse()
        return placed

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
    _name_field = "wo_name"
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
            m = rec.shift_minutes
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


async def _order_work_orders(mo):
    """Every operation of an order, cancelled ones aside — including the ones this
    scenario will not move, because they still occupy their work centre and still gate
    whatever waits on them."""
    await mo.fetch_related("work_orders")
    return [wo for wo in (mo.work_orders or []) if wo.state != "Cancelled"]


def _line_vals(scenario_id, work_order, slot_start, slot_end):
    """One proposal row. Shared so the forward and backward walks cannot disagree about
    what a proposed move looks like."""
    shift = None
    if work_order.scheduled_start:
        shift = round(
            (slot_start - work_order.scheduled_start).total_seconds() / 60.0, 1
        )
    return {
        "scenario": scenario_id,
        "work_order": work_order.id,
        "current_start": work_order.scheduled_start,
        "current_end": work_order.scheduled_end,
        "proposed_start": slot_start,
        "proposed_end": slot_end,
        "shift_minutes": shift,
    }
