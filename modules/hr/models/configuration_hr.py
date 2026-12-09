# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationHr(Model):
    """Employees settings."""

    __inherit__ = "Configuration"

    # Install-on-toggle: declaring installs_app is all that's needed — the base Configuration
    # mirrors the switch from the real install state and installs the module on save.
    #
    # Opt-in, because most companies never lend their staff money: it adds an Advances menu,
    # a button on every employee and (with Payroll) a deduction on payslips.
    hr_advances_enabled = Boolean(
        installs_app="hr_advance",
        description="Employee Advances",
        hint="Loans, salary advances and cash advances to employees, recovered from pay, "
        "settled by expense claims or repaid.",
    )
