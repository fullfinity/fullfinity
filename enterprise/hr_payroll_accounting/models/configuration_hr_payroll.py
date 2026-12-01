# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class ConfigurationHrPayroll(Model):
    """Company-level payroll journal. The posting ACCOUNTS are not settings — salary
    expense, net pay, deductions and contributions each name one account role at the
    role's own granularity, so payslip posting resolves them from Setup → Key Accounts
    rather than restating them here for a user to keep in sync."""

    __inherit__ = "Configuration"

    payroll_journal = ManyToOne("Journal", related_name="config_payroll_journal", company_scoped=True, groups=["payroll_manager"], on_delete="SET NULL", description="Payroll Journal", hint="Journal payroll entries post to. Leave blank to use the company's first Miscellaneous journal automatically.", default=lambda self: self._resolve_journal_default("Miscellaneous"), filter="Q(type='Miscellaneous')")

    payroll_payment_journal = ManyToOne("Journal", related_name="config_payroll_payment_journal", company_scoped=True, groups=["payroll_manager"], on_delete="SET NULL", description="Salary Payment Journal", hint="Bank or cash account salaries are paid from. Leave blank to use the company's first Bank journal automatically.", default=lambda self: self._resolve_journal_default(["Bank", "Cash"]), filter="Q(type__in=['Bank', 'Cash'])")

    # Both journal settings are true OVERRIDES: blank persists (a resolver is never written,
    # so a deliberately-empty setting is not pinned by the next save) and reads RESOLVE
    # through the `default=` above — to the company's first Miscellaneous journal for the
    # payroll accrual, and its first Bank/Cash journal for the salary payment itself.
