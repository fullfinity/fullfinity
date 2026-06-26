from fullfinity.engine.base import *


class ConfigurationHrExpense(Model):
    """Company-level expense settings. Posting and reimbursement read these
    explicitly — the module never guesses a journal/account by type (a company has
    several journals of each type, so discovery is ambiguous)."""

    __inherit__ = "Configuration"

    hr_expense_journal = ManyToOne(
        "Journal",
        related_name="config_hr_expense_journal",
        description="Expense Journal",
        hint="Miscellaneous journal the expense accrual entry posts to.",
        company_scoped=True,
        on_delete="SET NULL",
    )
    hr_reimburse_journal = ManyToOne(
        "Journal",
        related_name="config_hr_reimburse_journal",
        description="Reimbursement Journal",
        hint="Bank or Cash journal employees are reimbursed from.",
        company_scoped=True,
        on_delete="SET NULL",
    )
    employee_payable_account = ManyToOne(
        "Account",
        related_name="config_employee_payable",
        description="Employee Payable Account",
        hint="Liability account holding amounts owed to employees until reimbursed.",
        company_scoped=True,
        on_delete="SET NULL",
    )
