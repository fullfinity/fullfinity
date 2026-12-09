# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class PaymentHrAdvance(Model):
    """Payments that pay an advance out to an employee, or take it back.

    An advance is an ASSET — money the employee owes the company — so its payments settle on
    the Employee Advances account, never on Payables (where an expense reimbursement lands)
    nor on Receivables (which would put an employee in the aged receivables report). The
    partner says so, and the control account follows the partner."""

    __inherit__ = "Payment"

    _selection_add = {"partner_type": ["Advance"]}
    # Without this module nothing books on the advance account through a payment; a payment
    # already made reads as the movement it was in its direction.
    _selection_ondelete = {"partner_type": {"Advance": "Vendor"}}

    async def control_account(self):
        if self.partner_type == "Advance":
            await self.fetch_related("company")
            return await get_model("Account").resolve_role(
                "employee_advances", company_id=self.company.id, required=True
            )
        return await super().control_account()
