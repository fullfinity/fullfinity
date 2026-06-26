from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from datetime import datetime, timedelta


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
        hint="Machine: automated station. Human: manual labor. Combined: both required.",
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
    cost_per_hour = Monetary(
        default=0.0,
        description="Cost per Hour",
        currency_field="currency",
        hint="Hourly operating cost for this work center.",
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
    )

    note = Text(description="Description")

    # Computed fields
    work_order_count = Integer(
        default=0,
        description="Work Orders",
        calculate="compute_work_order_count",
        store=False,
    )

    async def get_default_currency(self):
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            return company.currency
        return None

    @Model.calculate()
    async def compute_work_order_count(self):
        for record in self:
            if not record.id:
                record.work_order_count = 0
                continue
            env = env_ctx.get()
            WorkOrder = get_model("WorkOrder")
            record.work_order_count = await WorkOrder.filter(
                work_center=record,
                state__nin=["Done", "Cancelled"],
            ).count()

    @Model.validate("capacity")
    async def validate_capacity(self):
        if (self.capacity or 0) <= 0:
            raise UserError("Capacity must be greater than zero.")

    @Model.validate("time_efficiency")
    async def validate_efficiency(self):
        if (self.time_efficiency or 0) <= 0:
            raise UserError("Time efficiency must be greater than zero.")

    @Model.validate("hours_per_day")
    async def validate_hours(self):
        if (self.hours_per_day or 0) <= 0 or (self.hours_per_day or 0) > 24:
            raise UserError("Working hours per day must be between 0 and 24.")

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

    async def get_available_minutes_on_date(self, target_date):
        """
        Get available minutes on a specific date, factoring in:
        1. Work schedule (resource calendar) with shift capacity factors
        2. Already scheduled work orders consuming capacity

        Falls back to hours_per_day if no schedule is assigned.
        """
        env = env_ctx.get()
        WorkOrder = get_model("WorkOrder")

        # Get total capacity from schedule or fallback
        lines = await self._get_schedule_lines()
        if lines is not None:
            holidays = await self._get_holidays()
            total_minutes = self.schedule.get_available_minutes_on_date(
                lines, target_date, holidays=holidays
            )
        else:
            total_minutes = (self.hours_per_day or 8.0) * 60

        # Subtract already-scheduled work orders
        scheduled = await WorkOrder.filter(
            work_center=self,
            scheduled_start__date=target_date,
            state__nin=["Done", "Cancelled"],
        ).all()

        used_minutes = sum((wo.expected_duration or 0) for wo in scheduled)

        return max(0, total_minutes - used_minutes)

    async def find_next_available_slot(self, after_dt, duration_minutes, max_days=90):
        """
        Find the next available time slot on this work center.

        Uses the work schedule calendar for precise interval-level scheduling.
        Falls back to simple day-based calculation if no schedule is assigned.

        Args:
            after_dt: datetime to start searching from
            duration_minutes: required duration in minutes (already adjusted for efficiency)
            max_days: maximum days to search forward

        Returns:
            (start_datetime, end_datetime, shift) or None
        """
        lines = await self._get_schedule_lines()

        if lines is not None:
            holidays = await self._get_holidays()
            return self.schedule.find_next_available_slot(
                lines,
                after_dt,
                duration_minutes,
                max_days=max_days,
                holidays=holidays,
            )
        else:
            # Fallback: assume work happens during full days
            daily_minutes = (self.hours_per_day or 8.0) * 60
            if duration_minutes <= daily_minutes:
                return (after_dt, after_dt + timedelta(minutes=duration_minutes), None)
            return None

    async def schedule_backward(self, deadline_dt, duration_minutes, max_days=90):
        """
        Schedule backward from a deadline on this work center.

        Args:
            deadline_dt: must finish by this datetime
            duration_minutes: required duration in minutes
            max_days: maximum days to search backward

        Returns:
            (start_datetime, end_datetime, shift) or None
        """
        lines = await self._get_schedule_lines()

        if lines is not None:
            holidays = await self._get_holidays()
            return self.schedule.schedule_backward(
                lines,
                deadline_dt,
                duration_minutes,
                max_days=max_days,
                holidays=holidays,
            )
        else:
            daily_minutes = (self.hours_per_day or 8.0) * 60
            if duration_minutes <= daily_minutes:
                start = deadline_dt - timedelta(minutes=duration_minutes)
                return (start, deadline_dt, None)
            return None
