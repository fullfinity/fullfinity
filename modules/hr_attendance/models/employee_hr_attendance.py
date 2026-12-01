# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class EmployeeAttendanceLink(Model):
    """The employee form's Attendances button: how many this employee has, and the list of them."""

    __inherit__ = "Employee"

    attendances = OneToMany("Attendance", related_name="employee", description="Attendances")
    attendance_count = Integer(
        default=0,
        store=False,
        aggregate=Count("attendances"),
        description="Attendances",
    )

    async def action_view_attendances(self):
        """Open this employee's attendances."""
        return await get_action(
            identifier="hr_attendance_action",
            global_filter=f"Q(employee__id={self.id})",
            ctx={"default_employee": self.id},
        )
