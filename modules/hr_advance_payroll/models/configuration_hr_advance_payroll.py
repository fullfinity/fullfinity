# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationHrAdvancePayroll(Model):
    """How much of one payslip may go to recovering advances."""

    __inherit__ = "Configuration"

    # Blank is a fact — "this company sets no ceiling of its own" — not zero, which would
    # stop every recovery. Blank falls back to the limit the employee's salary structure
    # carries by law (Saudi Arabia: 10%), else none. Net pay is always the outer limit.
    hr_advance_recovery_cap = Float(
        nullable=True,
        description="Maximum Recovery per Payslip",
        hint="The most of an employee's wage, in percent, that one payslip may take to recover "
        "loans and salary advances. What is cut back carries over to the next payslip. Leave "
        "blank to use the legal limit of the employee's salary structure, if it has one.",
        company_scoped=True, groups=["hr_manager"],
    )
