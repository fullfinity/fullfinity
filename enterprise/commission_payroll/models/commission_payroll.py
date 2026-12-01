# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class CommissionPayroll(Model):
    """Links a commission to the payslip that paid it out.

    Set when a payslip pulls the commission in (still Confirmed) and settled to
    Paid when that payslip is locked — see payslip_commission.py.
    """

    __inherit__ = "Commission"

    payslip = ManyToOne(
        "Payslip",
        related_name="commissions",
        on_delete="SET NULL",
        description="Payslip",
        hint="The payroll run that pays this commission out.",
    )
