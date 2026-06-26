from fullfinity.engine.base import *


class LeaveLedgerPayroll(Model):
    """Links a leave-balance consumption to the encashment payslip that paid it out.
    Lets Payslip._reconcile_on_lock post the negative entry exactly once (re-locking is
    idempotent — the link already exists) and gives the balance an audit trail back to
    the settlement."""

    __inherit__ = "LeaveLedger"

    payslip = ManyToOne(
        "Payslip",
        related_name="leave_ledger_entries",
        on_delete="SET NULL",
        description="Encashment Payslip",
    )
