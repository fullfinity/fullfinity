from fullfinity.engine.base import *


class LeaveType(Model):
    """A kind of leave (Annual, Sick, Unpaid, …). Carries the policy knobs;
    the actual balance lives in the LeaveLedger, never on this record."""

    _verbose_name = "Leave Type"
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, description="Leave Type")
    active = Boolean(default=True, description="Active")
    color = Char(max_length=32, description="Color")
    unit = Selection(
        choices=["Day", "Hour"],
        default="Day",
        description="Unit",
        hint="Whether requests of this type are measured in working days or hours.",
    )
    requires_approval = Boolean(
        default=True,
        description="Requires Approval",
        hint="If off, a submitted request is approved immediately (self-service).",
    )
    is_paid = Boolean(default=True, description="Paid")
    allow_negative = Boolean(
        default=False,
        description="Allow Negative Balance",
        hint="If off, a request that would overdraw the balance is blocked.",
    )
    accrual_plan = ManyToOne(
        "AccrualPlan",
        related_name="leave_types",
        on_delete="SET NULL",
        description="Accrual Plan",
        hint="If set, entitlement accrues continuously from the hire date per the "
        "plan. If empty, the balance is purely manual allocations.",
    )

    async def balance_for(self, employee, as_of=None):
        """Available balance = accrued entitlement (virtual, as of `as_of`) plus the
        ledger (manual allocations/adjustments minus approved time taken). The ledger
        holds consumption; accrual is computed, never posted."""
        LeaveLedger = get_model("LeaveLedger")
        ledger = await LeaveLedger.ledger_sum(employee, self)
        accrued = 0.0
        await self.fetch_related("accrual_plan")
        if self.accrual_plan:
            accrued = await self.accrual_plan.earned_to_date(employee, as_of)
        return round(accrued + ledger, 2)
