# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.Q import Q
from fullfinity.engine.action_builder import get_action
from datetime import datetime, time, timedelta

# A work order only occupies its work centre once somebody has committed to it.
# "Draft" is the routing an unconfirmed order is still planning — a proposal — and a
# finished or cancelled one is history; neither takes a slot away from real work.
_COMMITTED_WO_STATES_EXCLUDED = ["Draft", "Done", "Cancelled"]


class WorkCenter(Model):
    """
    Work Center - a machine, workstation, or production area where
    manufacturing operations take place.

    Uses a WorkSchedule (resource calendar) from core for finite capacity
    scheduling. The schedule defines exactly when the work center is
    available, including support for multiple shifts and night shifts
    that cross midnight.
    """

    _verbose_name = "Work Center"
    _order_by = ["sequence ASC", "name ASC"]

    name = Char(max_length=255, required=True, description="Work Center Name")
    code = Char(max_length=20, description="Code")
    active = Boolean(default=True, description="Active")
    sequence = Integer(default=10, description="Sequence")

    resource_type = Selection(
        choices=["Machine", "Human", "Combined"],
        default="Combined",
        description="Resource Type",
        hint="Machine: automated station.\nHuman: manual labor.\nCombined: both required.",
    )

    # Capacity
    capacity = Float(
        default=1.0,
        required=True,
        description="Capacity",
        hint="Number of units that can be processed simultaneously.",
    )
    time_efficiency = Float(
        default=100.0,
        description="Time Efficiency (%)",
        hint="100% means operations take exactly the estimated time.",
    )

    # Default timings (minutes)
    setup_time = Float(
        default=0.0,
        description="Setup Time (min)",
        hint="Default setup/changeover time before an operation starts.",
    )
    cleanup_time = Float(
        default=0.0,
        description="Cleanup Time (min)",
        hint="Default cleanup time after an operation completes.",
    )

    # Resource calendar (finite capacity)
    schedule = ManyToOne(
        "WorkSchedule",
        related_name="work_centers",
        description="Work Schedule",
        on_delete="SET NULL",
        hint="Resource calendar defining when this work center is available. "
        "Supports shifts and night shifts crossing midnight.",
    )

    # Fallback hours (used only when no schedule is assigned)
    hours_per_day = Float(
        default=8.0,
        description="Working Hours per Day",
        hint="Fallback when no work schedule is assigned.",
    )

    # Cost
    # The rate every work-order cost is derived from — manager-only, or the derived
    # figures are gated while their input is readable. See ManufacturingOrder.total_cost.
    cost_per_hour = Monetary(
        default=0.0,
        description="Cost per Hour",
        currency_field="currency",
        hint="Hourly operating cost for this work center.",
        groups=["mrp_manager_group"],
    )
    currency = ManyToOne(
        "Currency",
        related_name="work_centers",
        description="Currency",
        on_delete="RESTRICT",
        default=lambda self: self.get_default_currency(),
    )

    # Location / warehouse
    warehouse = ManyToOne(
        "Warehouse",
        related_name="work_centers",
        description="Warehouse",
        on_delete="SET NULL",
    )
    company = ManyToOne(
        "Company",
        related_name="work_centers",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        required=True,
    )

    note = Text(description="Description")

    # Computed fields
    # "Draft" is the routing a manufacturing order is still planning — it is not work this
    # centre has been given, so it isn't queued here.
    work_order_count = Integer(
        default=0,
        description="Work Orders",
        aggregate=Count("work_orders", filter=Q(state__nin=["Draft", "Done", "Cancelled"])),
        store=False,
    )

    async def get_default_currency(self):
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            return company.currency
        return None

    @Model.validate("capacity")
    async def validate_capacity(self):
        if (self.capacity) <= 0:
            raise UserError("Capacity must be greater than zero.")

    @Model.validate("time_efficiency")
    async def validate_efficiency(self):
        if (self.time_efficiency) <= 0:
            raise UserError("Time efficiency must be greater than zero.")

    @Model.validate("hours_per_day")
    async def validate_hours(self):
        if (self.hours_per_day) <= 0 or (self.hours_per_day) > 24:
            raise UserError("Working hours per day must be between 0 and 24.")

    # =========================================================================
    # OEE — how much of the planned time this work centre turned into good output
    # =========================================================================
    #
    # Three terms, each a fraction of the one before it, and the product of the three
    # is the number people mean by OEE:
    #
    #   Availability — of the time it was meant to run, how much it could.
    #   Performance  — of the time it ran, how much was at the expected rate.
    #   Quality      — of what it made, how much was good.
    #
    # Every input was already being recorded (a work order's expected and actual
    # durations, the stops above, scrap booked against an operation) and none of it was
    # being added up. Measured over a rolling window so the figure means "lately"
    # rather than "since we installed the software" — a machine that ran badly two
    # years ago is not a machine that runs badly.

    oee_availability = Float(
        default=0.0,
        precision=1,
        description="Availability (%)",
        calculate="compute_oee",
        store=False,
        readonly=True,
        groups=["mrp_manager_group"],
    )
    oee_performance = Float(
        default=0.0,
        precision=1,
        description="Performance (%)",
        calculate="compute_oee",
        store=False,
        readonly=True,
        groups=["mrp_manager_group"],
    )
    oee_quality = Float(
        default=0.0,
        precision=1,
        description="Quality (%)",
        calculate="compute_oee",
        store=False,
        readonly=True,
        groups=["mrp_manager_group"],
    )
    oee = Float(
        default=0.0,
        precision=1,
        description="OEE (%)",
        calculate="compute_oee",
        store=False,
        readonly=True,
        hint="Availability x Performance x Quality over the OEE window set in "
             "Manufacturing settings.",
        groups=["mrp_manager_group"],
    )
    is_down = Boolean(
        default=False,
        description="Down",
        calculate="compute_is_down",
        store=False,
        readonly=True,
        hint="A stop has been opened against this work centre and not yet closed.",
    )

    @Model.calculate("downtimes")
    async def compute_is_down(self):
        Downtime = get_model("WorkCenterDowntime")
        ids = [record.id for record in self if record.id]
        open_stops = set()
        if ids:
            for stop in await Downtime.filter(
                work_center__in=ids, date_end__isnull=True
            ).all():
                open_stops.add(stop.work_center_id)
        for record in self:
            record.is_down = record.id in open_stops

    @Model.calculate("downtimes", "work_orders")
    async def compute_oee(self):
        """One page of work centres, three grouped queries — never one per row.

        A list of work centres showing OEE is exactly the screen this is for, so a
        per-record query here would be paid once per machine on every render.
        """
        WorkOrder = get_model("WorkOrder")
        Downtime = get_model("WorkCenterDowntime")
        ScrapOrder = get_model("ScrapOrder")
        Configuration = get_model("Configuration")

        ids = [record.id for record in self if record.id]
        if not ids:
            for record in self:
                record.oee_availability = 0.0
                record.oee_performance = 0.0
                record.oee_quality = 0.0
                record.oee = 0.0
            return

        window_days = await Configuration.get_config("mrp_oee_window_days") or 30
        window_end = utc_now()
        window_start = window_end - timedelta(days=window_days)

        # 1. Work actually done in the window: expected against actual.
        expected_by_wc, actual_by_wc, produced_by_wc = {}, {}, {}
        finished = await WorkOrder.filter(
            work_center__in=ids,
            state="Done",
            actual_end__gte=window_start,
            actual_end__lte=window_end,
        ).all()
        for work_order in finished:
            wc_id = work_order.work_center_id
            expected_by_wc[wc_id] = expected_by_wc.get(wc_id, 0.0) + (
                work_order.expected_duration
            )
            actual_by_wc[wc_id] = actual_by_wc.get(wc_id, 0.0) + (
                work_order.actual_duration
            )
            produced_by_wc[wc_id] = produced_by_wc.get(wc_id, 0.0) + (
                work_order.qty_produced
            )

        # 2. Time lost to stops.
        stopped_by_wc = {}
        stops = await Downtime.filter(
            Q(work_center__in=ids)
            & Q(date_start__lt=window_end)
            & (Q(date_end__isnull=True) | Q(date_end__gt=window_start))
        ).all()
        for stop in stops:
            start = max(stop.date_start, window_start)
            end = min(stop.date_end or window_end, window_end)
            if end > start:
                stopped_by_wc[stop.work_center_id] = stopped_by_wc.get(
                    stop.work_center_id, 0.0
                ) + (end - start).total_seconds() / 60.0

        # 3. What had to be thrown away, booked against the operation that made it.
        scrapped_by_wc = {}
        scraps = await ScrapOrder.filter(
            work_order__work_center__in=ids,
            state="Done",
            scrap_date__gte=window_start,
        ).prefetch_related("work_order").all()
        for scrap in scraps:
            work_order = scrap.work_order
            if not work_order:
                continue
            scrapped_by_wc[work_order.work_center_id] = scrapped_by_wc.get(
                work_order.work_center_id, 0.0
            ) + scrap.quantity

        for record in self:
            lines = await record._get_schedule_lines()
            planned = 0.0
            if lines is not None:
                holidays = await record._get_holidays()
                day = window_start.date()
                while day < window_end.date():
                    planned += record.schedule.get_available_minutes_on_date(
                        lines, day, holidays=holidays
                    )
                    day += timedelta(days=1)
            else:
                planned = (record.hours_per_day or 8.0) * 60 * window_days
            planned *= max(1, int(record.capacity or 1))

            stopped = stopped_by_wc.get(record.id, 0.0)
            expected = expected_by_wc.get(record.id, 0.0)
            actual = actual_by_wc.get(record.id, 0.0)
            produced = produced_by_wc.get(record.id, 0.0)
            scrapped = scrapped_by_wc.get(record.id, 0.0)

            # An unmeasured term is 100%, not 0%: a machine nobody has recorded a stop
            # against has not been unavailable, and reporting 0% would make a brand new
            # work centre look like a broken one.
            availability = 100.0
            if planned > 0:
                availability = max(0.0, min(100.0, (planned - stopped) / planned * 100.0))

            performance = 100.0
            if actual > 0:
                performance = max(0.0, min(100.0, expected / actual * 100.0))

            quality = 100.0
            if produced + scrapped > 0:
                quality = max(0.0, min(100.0, produced / (produced + scrapped) * 100.0))

            record.oee_availability = round(availability, 1)
            record.oee_performance = round(performance, 1)
            record.oee_quality = round(quality, 1)
            record.oee = round(availability * performance * quality / 10000.0, 1)

    # =========================================================================
    # SCHEDULE-AWARE CAPACITY METHODS
    # =========================================================================

    async def _get_schedule_lines(self):
        """Fetch and return schedule lines, or None if no schedule is assigned."""
        await self.fetch_related("schedule")
        if not self.schedule:
            return None
        await self.schedule.fetch_related("lines")
        lines = self.schedule.lines or []
        # Pre-fetch shift objects for capacity_factor access
        for line in lines:
            await line.fetch_related("shift")
            line._shift_obj = line.shift
        return lines

    async def _get_holidays(self):
        """Holidays/closures affecting this work center: schedule-specific + company-wide."""
        await self.fetch_related("schedule")
        if not self.schedule:
            return None
        await self.fetch_related("company")
        return await self.schedule.get_applicable_holidays(company=self.company)

    async def bookings(self, start_dt, end_dt, ignore_work_order_ids=()):
        """Committed work-order bands overlapping ``[start_dt, end_dt)``.

        One query, returned as ``[start, end]`` pairs. `ignore_work_order_ids` drops
        orders whose placement is the very thing being decided — without it an
        operation being rescheduled collides with its own existing booking and the
        scheduler walks it forward forever.
        """
        WorkOrder = get_model("WorkOrder")
        ignore = {int(i) for i in (ignore_work_order_ids or ()) if i}
        work_orders = await WorkOrder.filter(
            work_center=self.id,
            scheduled_start__lt=end_dt,
            scheduled_end__gt=start_dt,
            state__nin=_COMMITTED_WO_STATES_EXCLUDED,
        ).all()
        return [
            [wo.scheduled_start, wo.scheduled_end]
            for wo in work_orders
            if wo.id not in ignore and wo.scheduled_start and wo.scheduled_end
        ]

    async def busy_bands(self, start_dt, end_dt, ignore_work_order_ids=()):
        """When this work centre is unavailable over ``[start_dt, end_dt)``.

        Two different things make it so, and both belong here because both are answers
        to the same question. `capacity` is how many units run side by side, so one
        booking on a three-slot centre blocks nothing — only the stretches where every
        slot is taken. A recorded STOP blocks everything: a machine that is down is not
        running one job fewer, it is running none.

        This is the single answer to "when is this work centre free?": the forward
        scheduler, the backward scheduler, the load board and the Gantt drag all read
        it, so none of them can drift from another.
        """
        WorkSchedule = get_model("WorkSchedule")
        bands = await self.bookings(start_dt, end_dt, ignore_work_order_ids)
        unavailable = WorkSchedule.saturated_bands(bands, self.capacity)
        unavailable.extend(await self.downtime_bands(start_dt, end_dt))
        return WorkSchedule.merge_time_bands(unavailable)

    async def downtime_bands(self, start_dt, end_dt):
        """Recorded stops overlapping ``[start_dt, end_dt)``.

        A stop that has not been closed is still happening, so it runs to the end of
        the window being asked about — planning into it would be planning work onto a
        machine that is broken right now.
        """
        Downtime = get_model("WorkCenterDowntime")
        stops = await Downtime.filter(
            Q(work_center=self.id)
            & Q(date_start__lt=end_dt)
            & (Q(date_end__isnull=True) | Q(date_end__gt=start_dt))
        ).all()
        return [[stop.date_start, stop.date_end or end_dt] for stop in stops]

    async def board_unavailability(cls, resource_ids=None, date_from=None, date_to=None):
        """Each listed work centre's unavailable time, for a resource board's rows:
        ``{"<id>": [[iso_start, iso_end], ...]}`` in UTC — its schedule's off-hours and
        holidays, plus recorded downtime (a stop still open runs to the window's end).

        Not its bookings: on the board those are the bars themselves."""
        if not resource_ids or not date_from or not date_to:
            return {}
        WorkSchedule = get_model("WorkSchedule")
        start = datetime.fromisoformat(str(date_from)[:10])
        end = datetime.fromisoformat(str(date_to)[:10])
        centres = await get_model("WorkCenter").filter(id__in=[int(i) for i in resource_ids]).all()
        await centres.fetch_related("schedule", "company")
        memo, out = {}, {}
        for centre in centres:
            bands = []
            if centre.schedule:
                key = (centre.schedule.id, centre.company_id)
                if key not in memo:
                    wall = await centre.schedule.nonworking_bands(date_from, date_to, company=centre.company)
                    memo[key] = WorkSchedule.wall_bands_to_utc(wall, centre.schedule.timezone)
                bands.extend([s, e] for s, e in memo[key])
            for s, e in await centre.downtime_bands(start, end):
                bands.append([WorkSchedule.as_naive_utc(s), WorkSchedule.as_naive_utc(e)])
            out[str(centre.id)] = WorkSchedule.iso_bands(WorkSchedule.merge_time_bands(bands))
        return out

    async def action_report_downtime(self):
        """Open a stop against this work centre."""
        return await get_action(
            model="WorkCenterDowntime",
            ctx={"default_work_center": self.id},
        )

    async def available_minutes_range(self, start, end, ignore_work_order_ids=()):
        """Gross, booked and free minutes over the half-open date range ``[start, end)``.

        Gross scales with `capacity` — a two-slot work centre offers two minutes of
        capacity for every calendar minute, which is exactly why a load board that
        ignored the field reported a fully-loaded pair of machines at 200%.
        """
        lines = await self._get_schedule_lines()
        capacity = max(1, int(self.capacity or 1))

        gross = 0.0
        if lines is not None:
            holidays = await self._get_holidays()
            day = start
            while day < end:
                gross += self.schedule.get_available_minutes_on_date(
                    lines, day, holidays=holidays
                )
                day += timedelta(days=1)
        else:
            gross = (self.hours_per_day or 8.0) * 60 * max(0, (end - start).days)
        gross *= capacity

        window_start = datetime.combine(start, time.min)
        window_end = datetime.combine(end, time.min)
        booked = 0.0
        for band_start, band_end in await self.bookings(
            window_start, window_end, ignore_work_order_ids
        ):
            # Clip to the window: an operation straddling a bucket edge is counted
            # against each bucket for the part that actually falls in it, so the
            # columns of a load board still add up to the operation.
            overlap_start = max(band_start, window_start)
            overlap_end = min(band_end, window_end)
            if overlap_end > overlap_start:
                booked += (overlap_end - overlap_start).total_seconds() / 60.0

        return {"gross": gross, "booked": booked, "free": max(0.0, gross - booked)}

    async def get_available_minutes_on_date(self, target_date, ignore_work_order_ids=()):
        """Minutes still free on a date: the calendar (times `capacity`) minus what is
        already booked."""
        totals = await self.available_minutes_range(
            target_date, target_date + timedelta(days=1), ignore_work_order_ids
        )
        return totals["free"]

    async def find_next_available_slot(self, after_dt, duration_minutes, max_days=90,
                                       ignore_work_order_ids=()):
        """
        Find the next slot on this work center that is both open on the calendar and
        not already fully booked.

        Uses the work schedule calendar for precise interval-level scheduling, and
        falls back to plain working days when no schedule is assigned. Either way the
        work centre's own commitments are subtracted first, so two operations can only
        share an instant when `capacity` says they may.

        Args:
            after_dt: datetime to start searching from
            duration_minutes: required duration in minutes (already adjusted for efficiency)
            max_days: maximum days to search forward
            ignore_work_order_ids: work orders whose current booking to disregard —
                the one being placed, and any others in the same planning pass

        Returns:
            (start_datetime, end_datetime, shift) or None
        """
        lines = await self._get_schedule_lines()
        busy = await self.busy_bands(
            after_dt, after_dt + timedelta(days=max_days), ignore_work_order_ids
        )

        if lines is not None:
            holidays = await self._get_holidays()
            # The schedule speaks its own clock (wall time where the plant runs); the start and
            # the bookings are instants in UTC. Asked in UTC, a Dubai plant's 08:00 became 08:00
            # UTC — noon in Dubai — so convert in, and the slot back out.
            schedule = self.schedule
            slot = schedule.find_next_available_slot(
                lines,
                schedule.utc_to_wall(after_dt),
                duration_minutes,
                max_days=max_days,
                holidays=holidays,
                busy=self._bands_on_clock(busy),
            )
            return self._slot_to_utc(slot)

        # Fallback: work happens during full days, so the only thing that can push an
        # operation out is another operation.
        daily_minutes = (self.hours_per_day or 8.0) * 60
        if duration_minutes > daily_minutes:
            return None
        start = self.first_gap_after(busy, after_dt, duration_minutes)
        return (start, start + timedelta(minutes=duration_minutes), None)

    def _bands_on_clock(self, bands):
        """UTC busy bands → the schedule's own clock, the form its slot methods compare in."""
        return [[self.schedule.utc_to_wall(start), self.schedule.utc_to_wall(end)]
                for start, end in bands or []]

    def _slot_to_utc(self, slot):
        """A slot the schedule answered on its own clock → instants in UTC, as stored."""
        if not slot:
            return slot
        start, end, shift = slot
        return (self.schedule.wall_to_utc(start), self.schedule.wall_to_utc(end), shift)

    @staticmethod
    def first_gap_after(busy, after_dt, duration_minutes):
        """The first moment at or after `after_dt` where `duration_minutes` fits between
        the saturated `busy` bands, ignoring the calendar.

        Used where working hours are not the constraint: the no-schedule fallback, and
        a planner dragging a bar on the board — a drag may deliberately place work out
        of hours, but it may never put two operations in a slot that only holds one.
        """
        span = timedelta(minutes=duration_minutes or 0)
        cursor = after_dt
        for band_start, band_end in busy:
            if band_end <= cursor:
                continue
            if band_start - cursor >= span:
                break
            cursor = max(cursor, band_end)
        return cursor

    @staticmethod
    def last_gap_before(busy, before_dt, duration_minutes):
        """The latest moment at or before `before_dt` where `duration_minutes` fits
        between the saturated `busy` bands, ignoring the calendar. Returns the END of
        that window — the mirror of `first_gap_after`, for placing work as late as it
        can go rather than as early.
        """
        span = timedelta(minutes=duration_minutes or 0)
        cursor = before_dt
        for band_start, band_end in reversed(busy):
            if band_start >= cursor:
                continue
            if cursor - band_end >= span:
                break
            cursor = min(cursor, band_start)
        return cursor

    async def schedule_backward(self, deadline_dt, duration_minutes, max_days=90,
                                ignore_work_order_ids=()):
        """
        Schedule backward from a deadline on this work center, skipping windows it is
        already fully booked for.

        Args:
            deadline_dt: must finish by this datetime
            duration_minutes: required duration in minutes
            max_days: maximum days to search backward
            ignore_work_order_ids: work orders whose current booking to disregard

        Returns:
            (start_datetime, end_datetime, shift) or None
        """
        lines = await self._get_schedule_lines()
        busy = await self.busy_bands(
            deadline_dt - timedelta(days=max_days), deadline_dt, ignore_work_order_ids
        )

        if lines is not None:
            holidays = await self._get_holidays()
            schedule = self.schedule
            slot = schedule.schedule_backward(
                lines,
                schedule.utc_to_wall(deadline_dt),
                duration_minutes,
                max_days=max_days,
                holidays=holidays,
                busy=self._bands_on_clock(busy),
            )
            return self._slot_to_utc(slot)

        daily_minutes = (self.hours_per_day or 8.0) * 60
        if duration_minutes > daily_minutes:
            return None
        span = timedelta(minutes=duration_minutes)
        cursor = deadline_dt
        for band_start, band_end in reversed(busy):
            if band_start >= cursor:
                continue
            if cursor - band_end >= span:
                break
            cursor = min(cursor, band_start)
        return (cursor - span, cursor, None)

    async def clamp_to_free_slot(self, start_dt, end_dt, ignore_work_order_ids=()):
        """Push ``[start_dt, end_dt)`` forward to the first window where this work
        centre still has a free unit, keeping its length. Returns
        ``(start, end, moved)`` — `moved` is False when the requested placement was
        already free."""
        duration_minutes = max(0.0, (end_dt - start_dt).total_seconds() / 60.0)
        busy = await self.busy_bands(
            start_dt, end_dt + timedelta(days=90), ignore_work_order_ids
        )
        start = self.first_gap_after(busy, start_dt, duration_minutes)
        if start == start_dt:
            return (start_dt, end_dt, False)
        return (start, start + (end_dt - start_dt), True)
