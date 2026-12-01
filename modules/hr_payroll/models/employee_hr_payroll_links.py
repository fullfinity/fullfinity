# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class EmployeePayslipLinksLink(Model):
    """The employee form's Payslips button: how many this employee has, and the list of them."""

    __inherit__ = "Employee"

    payslips = OneToMany("Payslip", related_name="employee", description="Payslips")
    payslip_count = Integer(
        default=0,
        store=False,
        aggregate=Count("payslips"),
        description="Payslips",
    )

    async def action_view_payslips(self):
        """Open this employee's payslips."""
        return await get_action(
            identifier="hr_payslip_action",
            global_filter=f"Q(employee__id={self.id})",
            ctx={"default_employee": self.id},
        )
