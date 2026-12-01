# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class WorkScheduleHoliday(Model):
    """
    Work Schedule Holiday - a one-off non-working day that overrides the recurring
    weekly WorkSchedule pattern: a public holiday or a planned closure/shutdown.

    Scope:
    - schedule set    -> applies only to that WorkSchedule.
    - schedule empty  -> company-wide: applies to every schedule in the company
                         (a public holiday entered once, not per work center). If
                         company is also empty, it applies to all companies.

    Duration:
    - Full-day closure: leave start_time/end_time empty (the whole day is non-working).
    - Half-day closure: set both (e.g. start_time=13.0, end_time=18.0 = closed from 1 PM).

    A multi-day shutdown is a single record (date_from..date_to). The closure is
    consumed by WorkSchedule.get_available_intervals_on_date, which subtracts the
    holiday window from the day's available intervals - so every scheduling consumer
    (work centers, MRP finite-capacity scheduling, future SLA clocks) honours it with
    no change to their own code.
    """

    _verbose_name = "Work Schedule Holiday"
    _order_by = ["date_from DESC", "name ASC"]

    name = Char(
        max_length=255,
        required=True,
        description="Holiday Name",
        hint="E.g., 'Christmas Day', 'Annual Shutdown', 'Diwali'.",
    )
    active = Boolean(default=True, description="Active")

    schedule = ManyToOne(
        "WorkSchedule",
        related_name="holidays",
        description="Work Schedule",
        on_delete="CASCADE",
        hint="Leave empty for a company-wide holiday that applies to every schedule.",
    )

    date_from = Date(required=True, description="From Date")
    # The From Date unless somebody gives a later one (compute_date_to).
    date_to = Date(
        required=True,
        description="To Date",
        hint="Same as From Date for a single day; later for a multi-day shutdown.",
        calculate="compute_date_to",
        store=True,
        readonly=False,
    )

    start_time = Float(
        nullable=True,
        description="Start Time",
        hint="Optional. Set with End Time for a half-day closure (24h decimal, e.g. 13.0 = 1 PM). "
        "Leave both empty for a full-day closure.",
    )
    end_time = Float(
        nullable=True,
        description="End Time",
        hint="Optional. Closed until this hour (24h decimal, e.g. 18.0 = 6 PM).",
    )

    company = ManyToOne(
        "Company",
        related_name="work_schedule_holidays",
        description="Company",
        on_delete="CASCADE",
        hint="For a company-wide holiday (no schedule), scopes it to this company. "
        "Leave empty to apply to all companies.",
    )

    @Model.calculate("date_from")
    async def compute_date_to(self):
        """A holiday entered with only its From Date is that single day — however it is
        created. A To Date given stands."""
        for holiday in self:
            holiday.date_to = holiday.date_to or holiday.date_from

    @Model.validate("date_from", "date_to")
    async def validate_dates(self):
        if self.date_from and self.date_to and self.date_to < self.date_from:
            raise UserError("To Date cannot be before From Date.")

    @Model.validate("start_time", "end_time")
    async def validate_times(self):
        has_start = self.start_time is not None
        has_end = self.end_time is not None
        if has_start != has_end:
            raise UserError(
                "Set both Start Time and End Time for a half-day closure, "
                "or leave both empty for a full-day closure."
            )
        for t in (self.start_time, self.end_time):
            if t is not None and (t < 0 or t >= 24):
                raise UserError("Times must be between 0.0 and 24.0.")
        if has_start and has_end and self.end_time <= self.start_time:
            raise UserError("End Time must be after Start Time.")

    def covers_date(self, target_date):
        """True if this (active) holiday covers target_date."""
        return bool(
            self.active
            and self.date_from
            and self.date_to
            and self.date_from <= target_date <= self.date_to
        )
