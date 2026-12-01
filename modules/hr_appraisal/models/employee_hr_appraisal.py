# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class EmployeeAppraisalLink(Model):
    """The employee form's Appraisals button: how many this employee has, and the list of them."""

    __inherit__ = "Employee"

    appraisals = OneToMany("Appraisal", related_name="employee", description="Appraisals")
    appraisal_count = Integer(
        default=0,
        store=False,
        aggregate=Count("appraisals"),
        description="Appraisals",
    )

    async def action_view_appraisals(self):
        """Open this employee's appraisals."""
        return await get_action(
            identifier="hr_appraisal_action",
            global_filter=f"Q(employee__id={self.id})",
            ctx={"default_employee": self.id},
        )
