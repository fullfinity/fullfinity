from fullfinity.engine.base import *


class ConfigurationHrPayroll(Model):
    """Company-level payroll posting accounts/journal. Read explicitly at post time
    (no guessing a journal/account by type)."""

    __inherit__ = "Configuration"

    payroll_journal = ManyToOne("Journal", related_name="config_payroll_journal", company_scoped=True, on_delete="SET NULL", description="Payroll Journal")
    salary_expense_account = ManyToOne("Account", related_name="config_salary_expense", company_scoped=True, on_delete="SET NULL", description="Salary Expense Account")
    net_pay_payable_account = ManyToOne("Account", related_name="config_net_pay_payable", company_scoped=True, on_delete="SET NULL", description="Net Pay Payable Account")
    deduction_payable_account = ManyToOne("Account", related_name="config_deduction_payable", company_scoped=True, on_delete="SET NULL", description="Deductions Payable Account")
    contribution_payable_account = ManyToOne("Account", related_name="config_contribution_payable", company_scoped=True, on_delete="SET NULL", description="Contributions Payable Account")
