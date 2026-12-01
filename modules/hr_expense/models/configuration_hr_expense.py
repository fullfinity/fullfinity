# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationHrExpense(Model):
    """Company-level expense settings. These are editable OVERRIDES: when a field is
    left blank, posting resolves a sensible default (the account role, and the first
    journal of the right type in the company) rather than forcing setup — so a fresh
    signup can post an expense without first configuring anything."""

    __inherit__ = "Configuration"

    hr_expense_journal = ManyToOne(
        "Journal",
        related_name="config_hr_expense_journal",
        description="Expense Journal",
        hint="Miscellaneous journal the expense accrual entry posts to. Leave blank to use "
        "the company's first Miscellaneous journal automatically.",
        company_scoped=True, groups=["hr_manager"],
        on_delete="SET NULL",
        default=lambda self: self._resolve_journal_default("Miscellaneous"),
        filter="Q(type='Miscellaneous')",
    )
    hr_reimburse_journal = ManyToOne(
        "Journal",
        related_name="config_hr_reimburse_journal",
        description="Reimbursement Journal",
        hint="Bank or Cash journal employees are reimbursed from. Leave blank to use the "
        "company's first Bank or Cash journal automatically.",
        company_scoped=True, groups=["hr_manager"],
        on_delete="SET NULL",
        default=lambda self: self._resolve_journal_default(["Bank", "Cash"]),
        filter="Q(type__in=['Bank', 'Cash'])",
    )
    hr_company_paid_journal = ManyToOne(
        "Journal",
        related_name="config_hr_company_paid_journal",
        description="Company-Paid Expenses",
        hint="Card or bank account that expenses paid by the company are charged to, when an "
        "expense doesn't name one. Leave blank to use the company's first Bank or Cash "
        "journal automatically.",
        company_scoped=True, groups=["hr_manager"],
        on_delete="SET NULL",
        default=lambda self: self._resolve_journal_default(["Bank", "Cash"]),
        filter="Q(type__in=['Bank', 'Cash'])",
    )
    # The employee payable account is the `employee_payable` role — resolved where the
    # reimbursement posts, not restated here. A setting naming one role at the role's own
    # granularity is the same account asked for twice, in two places.

    # Nothing prefills this form. Each journal field is a true OVERRIDE: blank persists (a
    # resolver is never written, so a deliberately-empty setting is not pinned by the next
    # save) and reads RESOLVE through the `default=` above, via the company's first journal
    # of the right type. Consumers therefore just read the setting instead of each carrying
    # its own copy of that fallback.
