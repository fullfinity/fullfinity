from fullfinity.engine.base import *
from datetime import date


class LeaveLedger(Model):
    """The single source of truth for leave balances. Every grant, accrual,
    adjustment, and approved request is one signed entry; the balance for an
    (employee, leave_type) is **always** the sum of its entries — there is no
    denormalized balance field that can drift.

    Sign convention: allocations/accruals are positive (they add entitlement);
    an approved request is negative (it consumes it)."""

    _verbose_name = "Leave Ledger Entry"
    _order_by = ["date DESC", "id DESC"]

    employee = ManyToOne(
        "Employee",
        related_name="leave_ledger",
        required=True,
        on_delete="CASCADE",
        description="Employee",
    )
    leave_type = ManyToOne(
        "LeaveType",
        related_name="ledger_entries",
        required=True,
        on_delete="RESTRICT",
        description="Leave Type",
    )
    date = Date(default=lambda self: date.today(), description="Date")
    quantity = Float(
        default=0.0,
        description="Quantity",
        hint="Positive = entitlement granted; negative = time taken.",
    )
    source = Selection(
        choices=["Allocation", "Request", "Accrual", "Adjustment"],
        default="Allocation",
        description="Source",
    )
    leave_request = ManyToOne(
        "LeaveRequest",
        related_name="ledger_entries",
        on_delete="SET NULL",
        description="Source Request",
    )
    company = ManyToOne(
        "Company",
        related_name="leave_ledger",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )

    async def ledger_sum(cls, employee, leave_type):
        """Sum of posted ledger entries for an (employee, leave_type): manual
        allocations + adjustments − approved time taken. Accrued entitlement is NOT
        here — it is computed virtually by AccrualPlan; use LeaveType.balance_for for
        the full available balance."""
        emp_id = employee.id if hasattr(employee, "id") else employee
        type_id = leave_type.id if hasattr(leave_type, "id") else leave_type
        entries = await cls.filter(employee=emp_id, leave_type=type_id).all()
        return round(sum(e.quantity or 0.0 for e in entries), 2)
