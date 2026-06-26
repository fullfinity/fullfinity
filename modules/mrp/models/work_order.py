from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from datetime import datetime, date as _date, timedelta as _timedelta


class WorkOrder(Model):
    """
    Work Order - an operation instance within a specific Manufacturing Order.

    Created from BomOperation templates when an MO is confirmed.
    Represents the actual work to be done at a specific work center.

    Lifecycle: Pending -> Ready -> In Progress -> Done / Cancelled
    """

    _verbose_name = "Work Order"
    _track = True
    _order_by = ["manufacturing_order ASC", "sequence ASC"]
    _controlled_edits = {
        "exclusions": ["state"],
        "condition": "Q(state__in=['Done', 'Cancelled'])",
    }

    manufacturing_order = ManyToOne(
        "ManufacturingOrder",
        related_name="work_orders",
        required=True,
        description="Manufacturing Order",
        on_delete="CASCADE",
    )
    name = Char(max_length=255, required=True, description="Operation Name")
    sequence = Integer(default=10, description="Sequence")

    state = Selection(
        choices=["Pending", "Ready", "In Progress", "Paused", "Done", "Cancelled"],
        default="Pending",
        description="Status",
    )

    work_center = ManyToOne(
        "WorkCenter",
        related_name="work_orders",
        required=True,
        description="Work Center",
        on_delete="RESTRICT",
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
    )
    qty_produced = Float(
        default=0.0,
        description="Quantity Produced",
        precision="uom__rounding",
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
    cost = Monetary(
        default=0.0,
        description="Cost",
        currency_field="manufacturing_order__currency",
        calculate="compute_cost",
        store=True,
    )

    note = Text(description="Instructions")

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
            await record.fetch_related("time_logs")
            logs = record.time_logs or []
            if logs:
                record.actual_duration = sum((log.duration or 0) for log in logs)
            elif record.actual_start and record.actual_end:
                delta = record.actual_end - record.actual_start
                record.actual_duration = delta.total_seconds() / 60.0
            else:
                record.actual_duration = 0

    @Model.calculate("time_logs", "time_logs__date_end")
    async def compute_is_working(self):
        for record in self:
            await record.fetch_related("time_logs")
            record.is_working = any((log.date_start and not log.date_end) for log in (record.time_logs or []))

    @Model.calculate("actual_duration", "work_center")
    async def compute_cost(self):
        for record in self:
            await record.fetch_related("work_center")
            if record.work_center and record.actual_duration:
                hours = (record.actual_duration or 0) / 60.0
                record.cost = hours * (record.work_center.cost_per_hour or 0)
            else:
                record.cost = 0

    async def _open_time_log(self):
        """Clock in: open a new time log for the current operator."""
        TimeLog = get_model("WorkOrderTimeLog")
        env = env_ctx.get()
        await TimeLog.create(
            work_order=self.id,
            user=env.user.id if env.user else None,
            date_start=datetime.now(),
        )

    async def _close_open_time_log(self):
        """Clock out: close the currently-open time log, if any."""
        TimeLog = get_model("WorkOrderTimeLog")
        open_log = await TimeLog.filter(work_order=self.id, date_end__isnull=True).order_by("date_start DESC").first()
        if open_log:
            await open_log.update(date_end=datetime.now())

    async def action_start(self):
        """Start (or resume) the work order — clocks the operator in."""
        if self.state not in ["Pending", "Ready", "Paused"]:
            raise UserError("Only pending, ready, or paused work orders can be started.")

        vals = {"state": "In Progress"}
        if not self.actual_start:
            vals["actual_start"] = datetime.now()
        await self.update(**vals)
        await self._open_time_log()

        # Also start the MO if not already started
        await self.fetch_related("manufacturing_order")
        if self.manufacturing_order.state == "Confirmed":
            await self.manufacturing_order.update(
                state="In Progress",
                actual_start=datetime.now(),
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
        await self.update(
            state="Done",
            actual_end=datetime.now(),
            qty_produced=self.quantity,
        )

        # Advance next work order
        await self._advance_next_work_order()

    async def _advance_next_work_order(self):
        """Make the next work order in sequence ready."""
        env = env_ctx.get()
        WorkOrder = get_model("WorkOrder")

        next_wo = (
            await WorkOrder.filter(
                manufacturing_order=self.manufacturing_order,
                sequence__gt=self.sequence,
                state="Pending",
            )
            .order_by("sequence ASC")
            .first()
        )

        if next_wo:
            await next_wo.update(state="Ready")

    async def action_cancel(self):
        if self.state == "Done":
            raise UserError("Cannot cancel a completed work order.")
        await self._close_open_time_log()
        await self.update(state="Cancelled")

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
        d0 = _date.fromisoformat(str(date_from)[:10])
        d1 = _date.fromisoformat(str(date_to)[:10])
        result = {}

        for wc in await WorkCenter.filter(active=True).all():
            lines = await wc._get_schedule_lines()
            if lines is None:
                continue  # no schedule → don't shade (treated as fully available)
            holidays = await wc._get_holidays()

            raw = []
            cur = d0
            while cur < d1:
                day_start = datetime.combine(cur, datetime.min.time())
                day_end = day_start + _timedelta(days=1)
                intervals = wc.schedule.get_available_intervals_on_date(
                    lines, cur, holidays=holidays
                )
                work = sorted((s, e) for (s, e, _shift, _factor) in intervals)
                cursor = day_start
                for s, e in work:
                    if s > cursor:
                        raw.append([cursor, s])  # gap before this shift = non-working
                    if e > cursor:
                        cursor = e
                if cursor < day_end:
                    raw.append([cursor, day_end])  # after the last shift
                cur = cur + _timedelta(days=1)

            # Merge adjacent/contiguous gaps (e.g. a full weekend) into one band.
            merged = []
            for s, e in raw:
                if merged and s <= merged[-1][1]:
                    if e > merged[-1][1]:
                        merged[-1][1] = e
                else:
                    merged.append([s, e])

            result[wc.id] = [[s.isoformat(), e.isoformat()] for s, e in merged]

        return result


class WorkOrderTimeLog(Model):
    """A single clock-in/clock-out interval on a work order.

    Summed into WorkOrder.actual_duration so paused gaps are excluded from the
    real working time, and records who did the work.
    """

    _verbose_name = "Work Order Time Log"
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
