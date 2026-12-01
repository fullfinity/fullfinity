# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class WorkScheduleLine(Model):
    """
    Work Schedule Line - a single time block in a work schedule.

    Defines when work happens on a specific day of the week.
    Night shifts that cross midnight use end_time < start_time
    (e.g., start_time=23.0, end_time=7.0).

    Times are stored as float hours: 8.0 = 08:00, 14.5 = 14:30, 23.0 = 23:00.
    """

    _verbose_name = "Schedule Line"
    _name_field = "day_of_week"
    _order_by = ["day_of_week ASC", "start_time ASC"]

    schedule = ManyToOne(
        "WorkSchedule",
        related_name="lines",
        required=True,
        description="Work Schedule",
        on_delete="CASCADE",
    )

    day_of_week = Selection(
        choices=[
            "Monday",
            "Tuesday",
            "Wednesday",
            "Thursday",
            "Friday",
            "Saturday",
            "Sunday",
        ],
        required=True,
        description="Day of Week",
    )

    # The shift's default hours fill a block that states none (compute_times_from_shift).
    start_time = Float(
        required=True,
        description="Start Time",
        hint="Hour in 24h format as decimal (e.g., 8.0 = 08:00, 14.5 = 14:30, 23.0 = 23:00).",
        calculate="compute_times_from_shift",
        store=True,
        readonly=False,
    )
    end_time = Float(
        required=True,
        description="End Time",
        hint="Hour in 24h format. If less than start_time, the shift crosses midnight.",
        calculate="compute_times_from_shift",
        store=True,
        readonly=False,
    )

    shift = ManyToOne(
        "Shift",
        related_name="schedule_lines",
        description="Shift",
        on_delete="SET NULL",
        hint="Shift this time block belongs to (affects cost multiplier and capacity).",
    )

    @Model.calculate("shift")
    async def compute_times_from_shift(self):
        """A shift's default hours fill a time block that states none — on a schedule line
        created through the API or an import as much as on the form. Hours given stand."""
        await self.fetch_related("shift")
        for line in self:
            shift = line.shift
            start, end = line.start_time, line.end_time
            if shift and shift.default_start_time is not None and not start:
                start = shift.default_start_time
            if shift and shift.default_end_time is not None and not end:
                end = shift.default_end_time
            line.start_time = start
            line.end_time = end

    @Model.validate("start_time", "end_time")
    async def validate_times(self):
        if self.start_time is None or self.end_time is None:
            return
        if self.start_time < 0 or self.start_time >= 24:
            raise UserError("Start time must be between 0.0 and 24.0.")
        if self.end_time < 0 or self.end_time >= 24:
            raise UserError("End time must be between 0.0 and 24.0.")
        if self.start_time == self.end_time:
            raise UserError("Start time and end time cannot be the same.")

    def crosses_midnight(self):
        """Check if this line crosses midnight (night shift)."""
        return (self.end_time) <= (self.start_time)

    def get_duration_hours(self):
        """Get duration of this time block in hours."""
        start = self.start_time
        end = self.end_time
        if end <= start:
            # Crosses midnight: e.g., 23.0 to 7.0 = 8 hours
            return (24.0 - start) + end
        else:
            return end - start
