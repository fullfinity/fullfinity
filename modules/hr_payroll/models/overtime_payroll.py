# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class OvertimePayroll(Model):
    """Links an approved overtime claim to the payslip that paid it. This is the
    per-tier basis behind the payslip's overtime total, and the guard that prevents a
    claim being valued by a second payslip (see Payslip._overtime / _link_overtime)."""

    __inherit__ = "Overtime"

    payslip = ManyToOne(
        "Payslip",
        related_name="overtime_claims",
        on_delete="SET NULL",
        description="Paid In",
    )
