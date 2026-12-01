# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class EmployeeTimeOffLink(Model):
    """The employee form's Time Off button: how many this employee has, and the list of them."""

    __inherit__ = "Employee"

    time_off_requests = OneToMany("TimeOffRequest", related_name="employee", description="Time Off")
    time_off_count = Integer(
        default=0,
        store=False,
        aggregate=Count("time_off_requests"),
        description="Time Off",
    )

    async def action_view_time_off(self):
        """Open this employee's time off."""
        return await get_action(
            identifier="hr_timeoff_request_action",
            global_filter=f"Q(employee__id={self.id})",
            ctx={"default_employee": self.id},
        )
