# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class EmployeeSchedulingLink(Model):
    """The employee form's Shifts button: how many this employee has, and the list of them."""

    __inherit__ = "Employee"

    work_shifts = OneToMany("WorkShift", related_name="employee", description="Shifts")
    work_shift_count = Integer(
        default=0,
        store=False,
        aggregate=Count("work_shifts"),
        description="Shifts",
    )

    async def action_view_work_shifts(self):
        """Open this employee's shifts."""
        return await get_action(
            identifier="work_shift_action",
            global_filter=f"Q(employee__id={self.id})",
            ctx={"default_employee": self.id},
        )
