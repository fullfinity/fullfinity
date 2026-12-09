# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class EmployeeHrAdvance(Model):
    """The employee form's Advances button: how many this employee has, and the list of them."""

    __inherit__ = "Employee"

    advances = OneToMany("EmployeeAdvance", related_name="employee", description="Advances")
    advance_count = Integer(
        default=0,
        store=False,
        aggregate=Count("advances"),
        description="Advances",
    )

    async def action_view_advances(self):
        """Open this employee's advances."""
        return await get_action(
            identifier="hr_advance_action",
            global_filter=f"Q(employee__id={self.id})",
            ctx={"default_employee": self.id},
        )
