# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class Shift(Model):
    """
    Shift - a named work period (e.g., Day Shift, Night Shift).

    Used by WorkScheduleLine to group time blocks into logical shifts.
    Shifts can have cost multipliers (e.g., night shift at 1.5x) and
    capacity factors (e.g., skeleton crew at 70%).
    """

    _verbose_name = "Shift"
    _order_by = ["sequence ASC", "name ASC"]

    name = Char(
        max_length=100,
        required=True,
        description="Shift Name",
        hint="E.g., 'Day Shift', 'Night Shift', 'Weekend'",
    )
    code = Char(max_length=20, description="Code")
    active = Boolean(default=True, description="Active")
    sequence = Integer(default=10, description="Sequence")
    color = Char(
        max_length=20,
        description="Color",
        hint="Color for calendar display.",
    )

    # Default times (used as hints when creating schedule lines)
    default_start_time = Float(
        default=8.0,
        description="Default Start Time",
        hint="Default start hour (24h format, e.g., 22.0 for 10 PM).",
    )
    default_end_time = Float(
        default=16.0,
        description="Default End Time",
        hint="Default end hour (24h format, e.g., 6.0 for 6 AM).",
    )

    # Cost and capacity factors
    cost_multiplier = Float(
        default=1.0,
        description="Cost Multiplier",
        hint="Multiplier for labor costs during this shift. E.g., 1.5 for night shift premium.",
    )
    capacity_factor = Float(
        default=1.0,
        description="Capacity Factor",
        hint="Fraction of work center capacity available. E.g., 0.7 for reduced crew.",
    )

    company = ManyToOne(
        "Company",
        related_name="shifts",
        description="Company",
        on_delete="CASCADE",
    )

    @Model.validate("cost_multiplier")
    async def validate_cost_multiplier(self):
        if (self.cost_multiplier) <= 0:
            raise UserError("Cost multiplier must be greater than zero.")

    @Model.validate("capacity_factor")
    async def validate_capacity_factor(self):
        if (self.capacity_factor) <= 0 or (self.capacity_factor) > 1:
            raise UserError("Capacity factor must be between 0 (exclusive) and 1 (inclusive).")

    @Model.validate("default_start_time", "default_end_time")
    async def validate_times(self):
        if self.default_start_time is not None:
            if self.default_start_time < 0 or self.default_start_time >= 24:
                raise UserError("Start time must be between 0 and 24.")
        if self.default_end_time is not None:
            if self.default_end_time < 0 or self.default_end_time >= 24:
                raise UserError("End time must be between 0 and 24.")
