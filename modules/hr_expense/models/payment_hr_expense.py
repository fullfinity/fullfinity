# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class PaymentHrExpense(Model):
    """Payments to an EMPLOYEE — an expense reimbursement.

    A reimbursement settles the employee payable the expense posting raised, which is
    neither a customer's receivable nor a vendor's payable. Booked as a Vendor payment it
    would land on Accounts Payable, where nothing it is meant to clear could ever reach it,
    and the employee's balance would stay open forever. So the partner says so, and the
    control account follows the partner — exactly the question `partner_type` exists to
    answer.
    """

    __inherit__ = "Payment"

    _selection_add = {"partner_type": ["Employee"]}
    # Without this app nothing books on the employee payable through a payment any more; a
    # payment already made reads as the outgoing payment it was.
    _selection_ondelete = {"partner_type": {"Employee": "Vendor"}}

    async def control_account(self):
        if self.partner_type == "Employee":
            await self.fetch_related("company")
            return await get_model("Account").resolve_role(
                "employee_payable", company_id=self.company.id, required=True
            )
        return await super().control_account()
