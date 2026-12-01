# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.Q import Q


class EmployeeContractLink(Model):
    """The employee form's Contracts button: how many this employee has, and the list of them."""

    __inherit__ = "Employee"

    contracts = OneToMany("Contract", related_name="employee", description="Contracts")
    contract_count = Integer(
        default=0,
        store=False,
        aggregate=Count("contracts"),
        description="Contracts",
    )

    async def _default_hire_date(self):
        """An employee with no Date of Joining started when their first contract did —
        the start of service an employee recorded before the date was required is given
        on upgrade. A cancelled contract never ran, so it does not count. A new employee
        has no contract yet and starts today."""
        if self.id:
            first = await (
                get_model("Contract")
                .filter(Q(employee=self.id) & ~Q(state="Cancelled"))
                .include_archived()
                .order_by("date_start ASC")
                .first()
            )
            if first is not None:
                return first.date_start
        return await super()._default_hire_date()

    async def action_view_contracts(self):
        """Open this employee's contracts."""
        return await get_action(
            identifier="hr_contract_action",
            global_filter=f"Q(employee__id={self.id})",
            ctx={"default_employee": self.id},
        )
