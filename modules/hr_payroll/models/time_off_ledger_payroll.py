# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class TimeOffLedgerPayroll(Model):
    """Links a leave-balance consumption to the encashment payslip that paid it out.
    Lets Payslip._reconcile_on_lock post the negative entry exactly once (re-locking is
    idempotent — the link already exists) and gives the balance an audit trail back to
    the settlement."""

    __inherit__ = "TimeOffLedger"

    payslip = ManyToOne(
        "Payslip",
        related_name="time_off_ledger_entries",
        on_delete="SET NULL",
        description="Encashment Payslip",
    )
