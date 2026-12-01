# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class ShiftTemplate(Model):
    """A reusable shift definition — a named start/end (and optional role & colour) that
    a scheduler picks instead of keying times by hand, e.g. "Morning 9–17", "Evening
    15–23", "Night 23–07". Selecting it on a shift fills the times (see
    ``WorkShift.onchange_template``). Configured from the Scheduling Setup tab."""

    _verbose_name = "Shift Template"
    _name_field = "name"
    _order_by = ["start_time ASC", "name ASC"]

    name = Char(max_length=128, required=True, index=True, description="Name", hint="E.g. Morning, Evening, Night.")
    start_time = Float(
        required=True, default=9.0, description="Start (hour)",
        hint="24h decimal — 9.0 = 9:00, 15.5 = 3:30 PM. An end before the start is treated as overnight.",
    )
    end_time = Float(required=True, default=17.0, description="End (hour)")
    role = ManyToOne(
        "ShiftRole", related_name="templates", on_delete="SET NULL", description="Default Role",
        hint="Applied to a shift that picks this template and has no role yet.",
    )
    color = Char(max_length=16, default="#4C6EF5", description="Color")
    active = Boolean(default=True, description="Active")
    company = ManyToOne(
        "Company", related_name="shift_templates", on_delete="CASCADE",
        default=lambda self: get_user_company(self), description="Company",
    )

    @property
    def duration_hours(self):
        span = self.end_time - self.start_time
        return span if span > 0 else span + 24.0  # overnight
