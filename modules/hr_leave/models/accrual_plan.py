from fullfinity.engine.base import *
from datetime import date, timedelta
from dateutil.relativedelta import relativedelta


class AccrualPlan(Model):
    """A country/policy-agnostic leave accrual rule. Accrual is **virtual and
    continuous**: there are no posted accrual entries — `earned_to_date` is a pure
    function of elapsed service from the employee's hire date, so entitlement grows
    every day (no waiting for a month boundary). Tenure tiers live in `levels`;
    the proration strategy is `accrual_method`. Country specifics (UAE, Bahrain,
    Saudi, …) are expressed as data over these same rails — never hardcoded."""

    _verbose_name = "Accrual Plan"
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, description="Plan Name")
    active = Boolean(default=True, description="Active")
    accrual_method = Selection(
        choices=["Worked Day", "Calendar Day", "Monthly", "Anniversary"],
        default="Worked Day",
        description="Accrual Method",
        hint="How elapsed service converts to entitlement. Worked Day prorates per "
        "working day on the schedule (excluding holidays); Calendar Day prorates per "
        "elapsed day; Monthly/Anniversary grant per completed month/service-year.",
    )
    cap = Float(
        default=0.0,
        description="Maximum Balance",
        hint="Cap on accrued entitlement (0 = uncapped).",
    )
    levels = OneToMany("AccrualLevel", related_name="plan", description="Tenure Tiers")

    @staticmethod
    def _to_date(value):
        return date.fromisoformat(value) if isinstance(value, str) else value

    def _annual_working_days(self, lines):
        """Estimate working days per year from the schedule's weekly pattern:
        distinct weekdays with hours × 52."""
        days = {line.day_of_week for line in (lines or []) if line.day_of_week}
        return (len(days) or 5) * 52

    async def _earn_segment(self, employee, seg_start, seg_end, annual_rate):
        """Entitlement earned over [seg_start, seg_end) under one tier's annual rate."""
        if seg_end <= seg_start:
            return 0.0
        method = self.accrual_method

        if method == "Anniversary":
            return ((seg_end - seg_start).days // 365) * annual_rate
        if method == "Monthly":
            rd = relativedelta(seg_end, seg_start)
            return (rd.years * 12 + rd.months) * (annual_rate / 12.0)
        if method == "Worked Day":
            await employee.fetch_related("work_schedule", "company")
            schedule = employee.work_schedule
            if schedule:
                await schedule.fetch_related("lines")
                lines = schedule.lines or []
                awd = self._annual_working_days(lines)
                if awd > 0:
                    holidays = await schedule.get_applicable_holidays(employee.company)
                    per_wd = annual_rate / awd
                    worked = 0
                    d = seg_start
                    while d < seg_end:
                        if schedule.get_available_minutes_on_date(lines, d, holidays=holidays) > 0:
                            worked += 1
                        d += timedelta(days=1)
                    return worked * per_wd
            # No schedule → fall back to calendar-day proration.

        # Calendar Day (and the Worked-Day fallback)
        return (seg_end - seg_start).days * (annual_rate / 365.25)

    async def earned_to_date(self, employee, as_of=None):
        """Total entitlement earned from the hire date up to `as_of` (default today),
        integrating across tenure tiers. Pure function — posts nothing."""
        as_of = self._to_date(as_of) or date.today()
        hire = self._to_date(employee.hire_date)
        if not hire or as_of <= hire:
            return 0.0
        await self.fetch_related("levels")
        levels = sorted(self.levels or [], key=lambda l: l.start_after_months or 0)
        if not levels:
            return 0.0

        total = 0.0
        for i, level in enumerate(levels):
            tier_start = hire + relativedelta(months=level.start_after_months or 0)
            if i + 1 < len(levels):
                tier_end = hire + relativedelta(months=levels[i + 1].start_after_months or 0)
            else:
                tier_end = as_of
            s = max(tier_start, hire)
            e = min(tier_end, as_of)
            if e <= s:
                continue
            annual_rate = (level.rate or 0.0) * (12 if level.rate_period == "Month" else 1)
            total += await self._earn_segment(employee, s, e, annual_rate)

        if self.cap and total > self.cap:
            total = self.cap
        return round(total, 2)


class AccrualLevel(Model):
    """A tenure tier within a plan: from `start_after_months` of service, entitlement
    accrues at `rate` per `rate_period`. One tier for Bahrain/UAE; two for Saudi
    (21/yr → 30/yr at 60 months); arbitrary tiers for anywhere else."""

    _verbose_name = "Accrual Tier"
    _order_by = ["start_after_months ASC"]

    plan = ManyToOne(
        "AccrualPlan",
        related_name="levels",
        required=True,
        on_delete="CASCADE",
        description="Plan",
    )
    start_after_months = Integer(
        default=0,
        description="Starts After (months)",
        hint="Months of service before this tier applies (0 = from joining).",
    )
    rate = Float(default=0.0, description="Rate")
    rate_period = Selection(
        choices=["Year", "Month"],
        default="Year",
        description="Per",
        hint="The denominator of the rate — 30 per Year, or 2.5 per Month.",
    )
    sequence = Integer(default=10, description="Sequence")
