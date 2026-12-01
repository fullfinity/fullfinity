# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.currency_convert import amount_in
from datetime import datetime, date as _date, timedelta as _timedelta
from fullfinity.modules.core.models._gantt_reschedule import (
    MOVE_ONLY_THIS,
    REPLAN_WHAT_FOLLOWS,
    RESCHEDULE_MODES as _ALL_RESCHEDULE_MODES,
    resolve_reschedule_mode,
)


class WorkOrder(Model):
    """
    Work Order - an operation instance within a specific Manufacturing Order.

    Created from BomOperation templates and represents the actual work to be
    done at a specific work center.

    Lifecycle: Draft -> Pending -> Ready -> In Progress -> Done / Cancelled

    "Draft" is the planned routing of an order that is not committed yet: a draft
    manufacturing order explodes its BoM's operations the same way it explodes its
    components, so the operator can see what will be run before confirming. A draft
    work order is deliberately invisible to everything that acts on work — the shop
    floor, capacity scheduling, the overview counters all select the live states by
    name — and confirm is what promotes it to Pending.
    """

    _verbose_name = "Work Order"
    _track = True
    _order_by = ["manufacturing_order ASC", "sequence ASC"]
    _controlled_edits = [{
        "rows": True,
        "exclusions": ["state"],
        "condition": "Q(state__in=['Done', 'Cancelled'])",
    }]
    _collaborate = True

    manufacturing_order = ManyToOne(
        "ManufacturingOrder",
        related_name="work_orders",
        required=True,
        description="Manufacturing Order",
        on_delete="CASCADE",
    )
    # Created from its MO (never on a standalone form) but has its own list views —
    # derive the company from the MO so those views isolate per company, matching how
    # ManufacturingOrder itself carries a company.
    company = ManyToOne(
        "Company",
        related_name="work_orders",
        description="Company",
        related_field="manufacturing_order__company",
        on_delete="CASCADE",
    )
    name = Char(max_length=255, required=True, description="Operation Name")
    sequence = Integer(default=10, description="Sequence")

    state = Selection(
        choices=["Draft", "Pending", "Ready", "In Progress", "Paused", "Done", "Cancelled"],
        default="Pending",
        description="Status",
        # The default stays "Pending" — that is what a work order created by an
        # already-confirmed order is. "Draft" is set explicitly by the order that
        # plans it before confirm.
    )

    work_center = ManyToOne(
        "WorkCenter",
        related_name="work_orders",
        required=True,
        description="Work Center",
        on_delete="RESTRICT",
    )
    # The machines this operation could run on, carried from the routing so planning
    # can move it without going back to the bill (which may have changed since).
    alternative_work_centers = ManyToMany(
        "WorkCenter",
        through="FkWorkOrderAlternative",
        through_fields=("work_order", "work_center"),
        related_name="alternative_for_work_orders",
        description="Or Any Of",
        clone=False,
    )

    bom_operation = ManyToOne(
        "BomOperation",
        related_name="work_orders",
        description="BOM Operation",
        on_delete="SET NULL",
    )

    uom = ManyToOne(
        "UoM",
        related_name="work_orders",
        related_field="manufacturing_order__uom",
        on_delete="SET NULL",
        store=False,
        description="Unit of Measure",
    )

    # Production info
    quantity = Float(
        default=1.0,
        description="Quantity",
        hint="Quantity to produce in this operation.",
        precision="uom__rounding",
        suffix_field="uom",
    )
    qty_produced = Float(
        default=0.0,
        description="Quantity Produced",
        precision="uom__rounding",
        suffix_field="uom",
    )

    # Timing
    expected_duration = Float(
        default=0.0,
        description="Expected Duration (min)",
    )
    actual_duration = Float(
        default=0.0,
        description="Actual Duration (min)",
        calculate="compute_actual_duration",
        store=True,
    )
    scheduled_start = Datetime(description="Scheduled Start")
    scheduled_end = Datetime(description="Scheduled End")
    actual_start = Datetime(description="Actual Start")
    actual_end = Datetime(description="Actual End")

    # Time tracking — individual start/stop intervals (excludes paused time).
    # The operations this one waits for, copied from the routing when the order is
    # confirmed. Empty on a sequential routing, where `sequence` is the order of work.
    blocked_by = ManyToMany(
        "WorkOrder",
        through="FkWorkOrderDependency",
        through_fields=("work_order", "blocked_by"),
        related_name="blocks",
        description="Blocked By",
        hint="Operations of this order that must finish before this one can start.",
        # A copy of what the routing said at confirm, not a plan to re-run: duplicating
        # an order must not link the copy to another order's operations.
        clone=False,
    )

    time_logs = OneToMany(
        "WorkOrderTimeLog",
        related_name="work_order",
        description="Time Logs",
    )
    is_working = Boolean(
        default=False,
        description="Working",
        calculate="compute_is_working",
        store=False,
        hint="True while an operator is actively clocked in (an open time log).",
    )

    # Cost
    # Manager-only, like the order's total cost it rolls up into — see
    # ManufacturingOrder.total_cost for why the gate is declared on the field.
    # The currency is mirrored onto the work order (rather than read through the
    # order) so the amount renders with its symbol on a form: the client resolves
    # `currency_field` against the form's own values.
    currency = ManyToOne(
        "Currency",
        related_name="work_orders",
        description="Currency",
        related_field="manufacturing_order__currency",
        store=False,
        on_delete="RESTRICT",
    )
    cost = Monetary(
        default=0.0,
        description="Cost",
        currency_field="currency",
        calculate="compute_cost",
        store=True,
        groups=["mrp_manager_group"],
    )

    # Work instructions are SNAPSHOTTED from the routing operation when the work order is
    # created (see ManufacturingOrder._create_work_orders), then editable per order — so a
    # supervisor can tailor one order without touching the BoM, and a completed order keeps
    # exactly what the operator saw even if the operation is revised later.
    worksheet = Text(
        description="Work Instructions",
        hint="Step-by-step instructions shown to the operator. Supports formatting and images.",
    )
    worksheet_document = File(
        description="Worksheet Document",
        hint="A PDF or drawing shown to the operator with this work order's instructions.",
    )

    # Related fields for display
    mo_name = Char(
        max_length=100,
        description="MO Reference",
        related_field="manufacturing_order__name",
        store=False,
    )
    product = ManyToOne(
        "Product",
        related_name="work_orders",
        description="Product",
        related_field="manufacturing_order__product_variant__product",
        store=False,
        on_delete="RESTRICT",
    )

    @Model.calculate("time_logs", "time_logs__duration", "actual_start", "actual_end")
    async def compute_actual_duration(self):
        """Actual worked minutes.

        When time logs exist, sum their durations — this is the real working time
        and correctly excludes paused gaps between intervals. Otherwise fall back
        to the plain actual_start→actual_end delta (e.g. when a duration is set
        directly without clocking in/out).
        """
        for record in self:
            logs = record.time_logs or []
            if logs:
                record.actual_duration = sum(log.duration for log in logs)
            elif record.actual_start and record.actual_end:
                delta = record.actual_end - record.actual_start
                record.actual_duration = delta.total_seconds() / 60.0
            else:
                record.actual_duration = 0

    @Model.calculate("time_logs", "time_logs__date_end")
    async def compute_is_working(self):
        for record in self:
            record.is_working = any((log.date_start and not log.date_end) for log in (record.time_logs or []))

    @Model.calculate("actual_duration", "work_center", "currency", "company")
    async def compute_cost(self):
        for record in self:
            if record.work_center and record.actual_duration:
                hours = record.actual_duration / 60.0
                # The centre's hourly rate is money in the CENTRE's currency; `cost` is
                # denominated in the manufacturing order's. Two independently-set currencies,
                # so the rate converts rather than being copied across.
                # Both currencies are read as RECORDS: a work order's own `currency` mirrors
                # `manufacturing_order__currency` and is not stored, so there is no column
                # behind `currency_id` to read.
                await record.fetch_related("work_center__currency")
                record.cost = await amount_in(
                    hours * record.work_center.cost_per_hour,
                    record.work_center.currency,
                    record.currency,
                    company_id=record.company.id if record.company else None,
                )
            else:
                record.cost = 0

    async def _open_time_log(self):
        """Clock in: open a new time log for the current operator."""
        TimeLog = get_model("WorkOrderTimeLog")
        env = env_ctx.get()
        await TimeLog.create(
            work_order=self.id,
            user=env.user.id if env.user else None,
            date_start=utc_now(),
        )

    async def _close_open_time_log(self):
        """Clock out: close the currently-open time log, if any."""
        TimeLog = get_model("WorkOrderTimeLog")
        open_log = await TimeLog.filter(work_order=self.id, date_end__isnull=True).order_by("date_start DESC").first()
        if open_log:
            await open_log.update(date_end=utc_now())

    async def action_start(self):
        """Start (or resume) the work order — clocks the operator in."""
        if self.state not in ["Pending", "Ready", "Paused"]:
            raise UserError("Only pending, ready, or paused work orders can be started.")

        # Only a DECLARED dependency is enforced. A routing that merely numbers its
        # operations has always let the floor work them in whatever order suited the
        # day, and quietly forbidding that now would break shops that rely on it — the
        # sequence is a running order, not a rule. Drawing a dependency is how a routing
        # says this one genuinely cannot start yet.
        if self.state != "Paused":
            await self.fetch_related("blocked_by")
            waiting_on = [
                predecessor
                for predecessor in (self.blocked_by or [])
                if predecessor.state not in ["Done", "Cancelled"]
            ]
            if waiting_on:
                raise UserError(
                    t(
                        "{operation} cannot start until {blockers} finished.",
                        operation=self.name,
                        blockers=summarize_list([w.name for w in waiting_on]),
                    )
                )

        vals = {"state": "In Progress"}
        if not self.actual_start:
            vals["actual_start"] = utc_now()
        await self.update(**vals)
        await self._open_time_log()

        # Also start the MO if not already started
        await self.fetch_related("manufacturing_order")
        if self.manufacturing_order.state == "Confirmed":
            await self.manufacturing_order.update(
                state="In Progress",
                actual_start=utc_now(),
            )

    async def action_pause(self):
        """Pause the work order — clocks the operator out without finishing."""
        if self.state != "In Progress":
            raise UserError("Only in-progress work orders can be paused.")
        await self._close_open_time_log()
        await self.update(state="Paused")

    async def action_resume(self):
        """Resume a paused work order — re-opens timing."""
        await self.action_start()

    async def action_done(self):
        """Complete the work order — clocks out any open interval."""
        if self.state not in ["In Progress", "Paused", "Pending", "Ready"]:
            raise UserError("Only active work orders can be completed.")

        await self._close_open_time_log()
        await self.record_component_consumption()
        await self.update(
            state="Done",
            actual_end=utc_now(),
            qty_produced=self.quantity,
        )

        # Advance next work order
        await self._advance_next_work_order()

    # =========================================================================
    # COMPONENT CONSUMPTION
    # =========================================================================

    async def record_component_consumption(self, consumed_by_plan=None):
        """Record the materials consumed at this station.

        A BoM line assigned to an operation belongs to that operation's work order,
        so it is consumed when the station finishes rather than in one lump at the end
        of the order. Quantities are written onto the component chain's consuming leg —
        the same ledger the Produce wizard writes to — so a component can never be
        counted twice: the wizard skips any demand already marked consumed here.

        `consumed_by_plan` maps plan id -> quantity for an operator who consumed
        something other than the planned amount. Omitted means backflush the plan.
        """
        await self.fetch_related("component_plans", "manufacturing_order")
        outstanding = [plan for plan in (self.component_plans or []) if not plan.components_consumed]
        if not outstanding:
            return []

        mo = self.manufacturing_order
        if not mo:
            return []
        await mo.fetch_related("picking_transfer", "component_transfer")
        consuming = mo.component_transfer or mo.picking_transfer
        if not consuming or consuming.state in ["Done", "Cancelled"]:
            return []

        TransferLine = get_model("TransferLine")
        recorded = []
        for plan in outstanding:
            wanted = (consumed_by_plan or {}).get(plan.id, plan.quantity)
            remaining = wanted
            for line in await TransferLine.filter(transfer_plan=plan.id).order_by("id ASC").all():
                take = min(line.planned_qty, remaining) if remaining > 0 else 0
                await line.update(done_qty=take)
                remaining -= take
            await plan.update(components_consumed=True)
            recorded.append(plan.id)

        return recorded

    async def _advance_next_work_order(self):
        """Release every operation this one was the last thing standing in the way of.

        On a straight-line routing that is the next operation, exactly as before. On a
        routing that branches, finishing one feed of an assembly step releases nothing
        until the other feeds are finished too — and finishing the step that fans out
        can release several at once, which is the whole reason for drawing a graph.
        """
        WorkOrder = get_model("WorkOrder")

        siblings = (
            await WorkOrder.filter(manufacturing_order=self.manufacturing_order_id)
            .exclude(state="Cancelled")
            .order_by("sequence ASC", "id ASC")
            .all()
        )
        MO = get_model("ManufacturingOrder")
        graph = await MO.routing_graph(siblings)
        settled = {wo.id for wo in siblings if wo.state == "Done"}
        settled.add(self.id)  # our own transition may not be visible on this read yet
        by_id = {wo.id: wo for wo in siblings}

        for work_order in siblings:
            if work_order.state != "Pending":
                continue
            predecessors = [p for p in graph.get(work_order.id, ()) if p in by_id]
            if all(predecessor in settled for predecessor in predecessors):
                await work_order.update(state="Ready")

    async def predecessors(self):
        """The operations of this order that must finish before this one starts."""
        WorkOrder = get_model("WorkOrder")
        siblings = (
            await WorkOrder.filter(manufacturing_order=self.manufacturing_order_id)
            .exclude(state="Cancelled")
            .order_by("sequence ASC", "id ASC")
            .all()
        )
        MO = get_model("ManufacturingOrder")
        graph = await MO.routing_graph(siblings)
        by_id = {wo.id: wo for wo in siblings}
        return [by_id[i] for i in graph.get(self.id, ()) if i in by_id]

    async def dependents(self):
        """Everything downstream of this operation, at any depth — what a move has to
        carry with it."""
        WorkOrder = get_model("WorkOrder")
        siblings = (
            await WorkOrder.filter(manufacturing_order=self.manufacturing_order_id)
            .exclude(state="Cancelled")
            .order_by("sequence ASC", "id ASC")
            .all()
        )
        MO = get_model("ManufacturingOrder")
        graph = await MO.routing_graph(siblings)
        by_id = {wo.id: wo for wo in siblings}

        successors_of = {}
        for work_order_id, predecessor_ids in graph.items():
            for predecessor_id in predecessor_ids:
                successors_of.setdefault(predecessor_id, []).append(work_order_id)

        found, frontier = [], list(successors_of.get(self.id, ()))
        seen = set()
        while frontier:
            current = frontier.pop(0)
            if current in seen or current not in by_id:
                continue
            seen.add(current)
            found.append(by_id[current])
            frontier.extend(successors_of.get(current, ()))
        return sorted(found, key=lambda w: (w.sequence, w.id))

    async def action_cancel(self):
        if self.state == "Done":
            raise UserError("Cannot cancel a completed work order.")
        await self._close_open_time_log()
        await self.update(state="Cancelled")

    # States whose schedule is history, not a plan — a cascade must never move them.
    _RESCHEDULABLE_STATES = ("Draft", "Pending", "Ready")

    # The board offers all three: the picker's list is declared in the Gantt view's
    # `reschedule_modes` and pinned against this tuple by the module's tests, so a
    # planner is never shown a choice this method would refuse.
    RESCHEDULE_MODES = _ALL_RESCHEDULE_MODES

    async def gantt_reschedule(self, scheduled_start=None, scheduled_end=None, mode=None):
        """Move this operation on the Schedule board.

        `mode` is the planner's answer to what should happen to everything downstream,
        and it is the whole reason this method exists rather than a plain date write:

          * Shift the Chain (the default) — every later operation moves by the same
            signed delta, so gaps a planner deliberately left survive.
          * Re-plan What Follows — the tail is handed back to the forward scheduler,
            which re-derives each operation's earliest legal start and places it on a
            slot its work centre actually has free. A delay is absorbed into whatever
            slack exists instead of being propagated whole.
          * Move Only This — the dates are written exactly as dropped and nothing else
            moves. No clamp is applied either: the planner asked for this position, and
            the board reports (and draws) whatever links it broke.

        The board draws a finish-to-start arrow between consecutive operations of a
        manufacturing order, so moving one and leaving the rest breaks the very
        constraint it is displaying — silently, because nothing validates it. This
        owns the whole move: the operation the planner dragged, plus every later
        operation of the same order, shifted by the SAME delta so the gaps a planner
        deliberately left are preserved. One call, one transaction — a cascade that
        half-applies leaves a routing that looks right and is not.

        The delta is signed, so dragging earlier pulls the tail back exactly as
        dragging later pushes it out.

        Two things are refused rather than guessed at:
          * a move that would start this operation before the one feeding it ends —
            the planner is told to drag that earlier operation instead, which moves
            the whole chain;
          * an operation already under way or finished — its dates are a record of
            what happened, so the cascade steps over it and says so.
        """
        if not scheduled_start:
            raise UserError(t("A start date is required to reschedule an operation."))

        mode = resolve_reschedule_mode(mode, self.RESCHEDULE_MODES)

        new_start = self._as_dt(scheduled_start)
        new_end = self._as_dt(scheduled_end) or new_start
        old_start = self._as_dt(self.scheduled_start)

        if self.state not in self._RESCHEDULABLE_STATES:
            raise UserError(
                t("{operation} is {state} — its dates record what happened and cannot be moved.",
                  operation=self.name, state=self.state)
            )

        WorkOrder = get_model("WorkOrder")
        mo_id = self.manufacturing_order_id

        # Move Only This takes the drop literally — no predecessor clamp, no capacity
        # clamp, no cascade. Every other mode exists to keep the routing consistent;
        # this one exists for the planner who is about to fix the rest by hand, so the
        # honest thing is to place the bar where they put it and say what that broke.
        if mode == MOVE_ONLY_THIS:
            await self.update(scheduled_start=new_start, scheduled_end=new_end)
            violated = await self._violated_links()
            if violated:
                return {
                    "type": "notify",
                    "color": "orange",
                    "message": t_plural(
                        "{operation} moved. {names} now conflicts with it.",
                        "{operation} moved. {names} now conflict with it.",
                        count=len(violated), operation=self.name,
                        names=summarize_list([v["name"] for v in violated]),
                    ),
                    # The links the board should now draw as broken. Reported rather
                    # than re-derived in the browser: whether a bar starting the moment
                    # another ends is a conflict depends on whether the model plans in
                    # datetimes or whole days, and only the model knows which.
                    "violations": [{"from": v["from"], "to": v["to"]} for v in violated],
                }
            return {"type": "notify", "color": "green",
                    "message": t("{operation} rescheduled.", operation=self.name),
                    "violations": []}

        # A predecessor is never pulled along: cascading backwards runs the chain into
        # today and then into a past it cannot be scheduled in. But refusing the drop
        # outright made the board unusable, because the scheduler leaves NO slack —
        # _schedule_forward starts each operation exactly when the previous one ends —
        # so every earlier drag of a successor was a violation and nothing could ever be
        # pulled in. Clamp to the earliest legal start instead: the bar lands flush
        # against the operation feeding it, which honours the intent and shows the
        # constraint rather than describing it.
        #
        # On a branching routing an operation can be fed by several, and it is the LAST
        # of them to finish that decides when this one may start — clamping to any one
        # feed would draw a bar starting before work it is waiting on.
        blocking = await self.predecessors()
        clamped_behind = None
        latest_end, latest_name = None, None
        for predecessor in blocking:
            end = self._as_dt(predecessor.scheduled_end)
            if end and (latest_end is None or end > latest_end):
                latest_end, latest_name = end, predecessor.name
        if latest_end and new_start < latest_end:
            # Keep the length the planner dropped; only the position is constrained.
            span = (new_end - new_start) if new_end else _timedelta()
            new_start = latest_end
            new_end = latest_end + span
            clamped_behind = latest_name

        # A board that lets a planner stack two operations on a one-machine work centre
        # is drawing a schedule the shop cannot run. The drop is honoured as far as the
        # centre allows and pushed to the first free window otherwise — the same clamp
        # the predecessor rule above uses, and reading the same answer to "when is this
        # work centre free?" as the scheduler and the load board.
        clamped_capacity = None
        if self.work_center_id and new_end > new_start:
            await self.fetch_related("work_center")
            new_start, new_end, moved = await self.work_center.clamp_to_free_slot(
                new_start, new_end, ignore_work_order_ids=[self.id]
            )
            if moved:
                clamped_capacity = self.work_center.name

        await self.update(scheduled_start=new_start, scheduled_end=new_end)

        delta = (new_start - old_start) if old_start else None
        if not delta:
            if clamped_capacity:
                return {
                    "type": "notify", "color": "blue",
                    "message": t("{work_center} is fully booked then — {operation} stayed where it was.",
                                 work_center=clamped_capacity, operation=self.name),
                }
            if clamped_behind:
                return {
                    "type": "notify", "color": "blue",
                    "message": t("{operation} already starts as early as {predecessor} allows.",
                                 operation=self.name, predecessor=clamped_behind),
                }
            return {"type": "notify", "color": "green",
                    "message": t("{operation} rescheduled.", operation=self.name)}

        # Everything downstream, at any depth — on a branching routing that is not
        # "everything with a higher sequence": a parallel operation feeding the same
        # assembly step has no reason to move because this one did.
        later = await self.dependents()

        if mode == REPLAN_WHAT_FOLLOWS:
            return await self._replan_tail(later, clamped_behind, clamped_capacity)

        moved, frozen = 0, []
        for wo in later:
            if wo.state not in self._RESCHEDULABLE_STATES:
                frozen.append(wo.name)
                continue
            start = self._as_dt(wo.scheduled_start)
            if not start:
                continue  # unscheduled: nothing to shift
            end = self._as_dt(wo.scheduled_end)
            await wo.update(
                scheduled_start=start + delta,
                scheduled_end=(end + delta) if end else None,
            )
            moved += 1

        if frozen:
            return {
                "type": "notify",
                "color": "orange",
                "message": t_plural(
                    "Moved {count} later operation. {names} is already under way and stayed put.",
                    "Moved {count} later operations. {names} are already under way and stayed put.",
                    count=moved, names=summarize_list(frozen),
                ),
            }
        if clamped_capacity:
            if moved:
                return {
                    "type": "notify", "color": "blue",
                    "message": t_plural(
                        "{work_center} was full — moved to the next free slot, carrying "
                        "{count} later operation with it.",
                        "{work_center} was full — moved to the next free slot, carrying "
                        "{count} later operations with it.",
                        count=moved, work_center=clamped_capacity,
                    ),
                }
            return {
                "type": "notify", "color": "blue",
                "message": t("{work_center} was full — {operation} moved to the next free slot.",
                             work_center=clamped_capacity, operation=self.name),
            }
        if clamped_behind:
            return {
                "type": "notify", "color": "blue",
                "message": t("Moved as early as {predecessor} allows.", predecessor=clamped_behind),
            }
        if not moved:
            return {"type": "notify", "color": "green",
                    "message": t("{operation} rescheduled.", operation=self.name)}
        return {
            "type": "notify",
            "color": "green",
            "message": t_plural(
                "Rescheduled, carrying {count} later operation with it.",
                "Rescheduled, carrying {count} later operations with it.",
                count=moved,
            ),
        }

    async def _replan_tail(self, later, clamped_behind, clamped_capacity):
        """Hand everything downstream back to the forward scheduler.

        The dragged operation is already placed and is left alone — it becomes a fixed
        point the pass schedules around. Each operation below it then gets its earliest
        legal start re-derived from the work actually feeding it and is placed on a slot
        its work centre has free, so a delay is absorbed into whatever slack exists
        rather than propagated whole, and the tail never lands on a weekend or on top of
        another booking the way a blind delta shift can.
        """
        MO = get_model("ManufacturingOrder")
        manufacturing_order = await MO.filter(id=self.manufacturing_order_id).first()
        if not manufacturing_order:
            return {"type": "notify", "color": "green",
                    "message": t("{operation} rescheduled.", operation=self.name)}

        movable = [wo for wo in later if wo.state in self._RESCHEDULABLE_STATES]
        frozen = [wo.name for wo in later if wo.state not in self._RESCHEDULABLE_STATES]
        before = {wo.id: (wo.scheduled_start, wo.scheduled_end) for wo in movable}

        if movable:
            await manufacturing_order._schedule_forward(
                replan_only_ids={wo.id for wo in movable}
            )

        # What actually moved, read back rather than assumed: the scheduler may leave an
        # operation exactly where it was, and reporting a re-plan of records that did not
        # change would overstate what happened.
        WorkOrder = get_model("WorkOrder")
        moved = 0
        if before:
            for wo in await WorkOrder.filter(id__in=list(before)).all():
                if (wo.scheduled_start, wo.scheduled_end) != before[wo.id]:
                    moved += 1

        if frozen:
            return {
                "type": "notify",
                "color": "orange",
                "message": t_plural(
                    "Re-planned {count} later operation. {names} is already under way and stayed put.",
                    "Re-planned {count} later operations. {names} are already under way and stayed put.",
                    count=moved, names=summarize_list(frozen),
                ),
            }
        if clamped_capacity:
            return {
                "type": "notify", "color": "blue",
                "message": t_plural(
                    "{work_center} was full — moved to the next free slot and re-planned "
                    "{count} later operation.",
                    "{work_center} was full — moved to the next free slot and re-planned "
                    "{count} later operations.",
                    count=moved, work_center=clamped_capacity,
                ),
            }
        if clamped_behind:
            return {
                "type": "notify", "color": "blue",
                "message": t_plural(
                    "Moved as early as {predecessor} allows and re-planned {count} later operation.",
                    "Moved as early as {predecessor} allows and re-planned {count} later operations.",
                    count=moved, predecessor=clamped_behind,
                ),
            }
        if not moved:
            return {"type": "notify", "color": "green",
                    "message": t("{operation} rescheduled — nothing downstream had to move.",
                                 operation=self.name)}
        return {
            "type": "notify",
            "color": "green",
            "message": t_plural(
                "Rescheduled, re-planning {count} later operation around it.",
                "Rescheduled, re-planning {count} later operations around it.",
                count=moved,
            ),
        }

    async def _violated_links(self):
        """The links into and out of this operation that no longer hold.

        Each is ``{"from", "to", "name"}`` — the pair so the board can draw that arrow
        as broken, the name so the toast can say which operation it clashes with.

        Only DIRECT neighbours are named: an operation two steps down is reachable
        only through a link that is itself either satisfied or already listed, so
        walking the whole tail would report the same break several times over.
        """
        start = self._as_dt(self.scheduled_start)
        end = self._as_dt(self.scheduled_end)
        violated = []

        for predecessor in await self.predecessors():
            predecessor_end = self._as_dt(predecessor.scheduled_end)
            if start and predecessor_end and start < predecessor_end:
                violated.append(
                    {"from": predecessor.id, "to": self.id, "name": predecessor.name}
                )

        WorkOrder = get_model("WorkOrder")
        siblings = (
            await WorkOrder.filter(manufacturing_order=self.manufacturing_order_id)
            .exclude(state="Cancelled")
            .all()
        )
        MO = get_model("ManufacturingOrder")
        graph = await MO.routing_graph(siblings)
        for sibling in siblings:
            if self.id not in graph.get(sibling.id, ()):
                continue
            sibling_start = self._as_dt(sibling.scheduled_start)
            if end and sibling_start and sibling_start < end:
                violated.append(
                    {"from": self.id, "to": sibling.id, "name": sibling.name}
                )

        return violated

    def _as_dt(self, value):
        """Datetimes arrive from the board as naive-UTC ISO strings."""
        if isinstance(value, str):
            try:
                return datetime.fromisoformat(value)
            except (ValueError, TypeError):
                return None
        return value

    async def gantt_nonworking(cls, date_from=None, date_to=None):
        """Non-working time per work center over [date_from, date_to) for the
        Schedule (Gantt) board's capacity shading.

        Returns ``{work_center_id: [[iso_start, iso_end], ...]}`` — the COMPLEMENT
        of each center's working intervals (its WorkSchedule + applicable holidays:
        schedule-specific and company-wide). Centers with no schedule are omitted
        (nothing to shade). Classmethod (no record needed) — called via the view
        data_method path with no ids.
        """
        if not date_from or not date_to:
            return {}

        WorkCenter = get_model("WorkCenter")
        result = {}

        for wc in await WorkCenter.filter(active=True).prefetch_related("schedule", "company").all():
            if not wc.schedule:
                continue  # no schedule → don't shade (treated as fully available)
            # Off-hours + applicable holidays via the shared core algorithm.
            bands = await wc.schedule.nonworking_bands(date_from, date_to, company=wc.company)
            if bands:
                result[wc.id] = [[s.isoformat(), e.isoformat()] for s, e in bands]

        return result


class WorkOrderTimeLog(Model):
    """A single clock-in/clock-out interval on a work order.

    Summed into WorkOrder.actual_duration so paused gaps are excluded from the
    real working time, and records who did the work.
    """

    _verbose_name = "Work Order Time Log"
    _name_field = "work_order"
    _order_by = ["date_start ASC"]

    work_order = ManyToOne(
        "WorkOrder",
        related_name="time_logs",
        required=True,
        description="Work Order",
        on_delete="CASCADE",
    )
    user = ManyToOne(
        "User",
        related_name="work_order_time_logs",
        description="Operator",
        on_delete="SET NULL",
    )
    date_start = Datetime(required=True, description="Start")
    date_end = Datetime(description="End")
    duration = Float(
        default=0.0,
        description="Duration (min)",
        calculate="compute_duration",
        store=True,
    )

    @Model.calculate("date_start", "date_end")
    async def compute_duration(self):
        for record in self:
            if record.date_start and record.date_end:
                record.duration = (record.date_end - record.date_start).total_seconds() / 60.0
            else:
                record.duration = 0.0


class FkWorkOrderDependency(Model):
    _verbose_name = "Work Order Dependency"
    _unique_together = [("work_order", "blocked_by")]

    work_order = ManyToOne("WorkOrder", related_name="dependency_links", on_delete="CASCADE")
    blocked_by = ManyToOne("WorkOrder", related_name="blocking_links", on_delete="CASCADE")


class FkWorkOrderAlternative(Model):
    _verbose_name = "Work Order Alternative Work Center"
    _unique_together = [("work_order", "work_center")]

    work_order = ManyToOne("WorkOrder", related_name="alternative_links", on_delete="CASCADE")
    work_center = ManyToOne("WorkCenter", related_name="work_order_alternative_links", on_delete="CASCADE")
