# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class AdvanceMovementPayroll(Model):
    """A Payroll Deduction movement names the locked payslip that took it, so locking again
    records nothing twice and cancelling the payslip removes exactly what it recorded."""

    __inherit__ = "AdvanceMovement"

    payslip = ManyToOne("Payslip", related_name="advance_movements", on_delete="SET NULL", description="Payslip")
