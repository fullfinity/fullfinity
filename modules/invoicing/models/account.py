from fullfinity.engine.base import *


class Account(Model):
    _verbose_name = "Account"
    _track = True
    code = Char(
        max_length=20,
        description="Account Code",
        required=True,
    )
    name = Char(
        max_length=255,
        description="Account Name",
        required=True,
    )
    type = Selection(
        choices=[
            # Asset Accounts
            "Bank and Cash",
            "Receivable",
            "Current Assets",
            "Non-Current Assets",
            "Prepayments",
            "Fixed Assets",
            # Liability Accounts
            "Payable",
            "Current Liability",
            "Credit Card",
            "Non-Current Liability",
            # Equity Accounts
            "Equity",
            "Current Year Earnings",
            # Income Accounts
            "Income",
            "Other Income",
            # Expense Accounts
            "Expense",
            "Cost of Revenue",
            "Depreciation",
            "Finance Cost",
        ],
        description="Account Type",
        required=True,
    )
    reconcile = Boolean(
        description="Allow Reconciliation?",
        default=False,
    )
    companies = ManyToMany(
        "Company",
        related_name="accounts",
        through="FkAccountCompany",
        description="Companies",
    )

    balance = Float(
        description="Balance",
        calculate="get_balance",
        store=False,
    )

    @Model.calculate("journal_entry_lines")
    async def get_balance(self) -> float:
        """
        Compute the current balance by summing journal entry lines.
        Filters by active company for multi-company isolation.
        Only includes Posted entries for accurate balance.
        """
        for record in self:
            env = env_ctx.get()
            company_ids = env.active_company_ids

            # Build filter with company isolation and Posted state
            base_filter = Q(account=record) & Q(entry__state="Posted")
            if company_ids:
                base_filter = base_filter & Q(company__in=company_ids)

            journal_lines = await get_model("JournalEntryLine").filter(base_filter).all()

            record.balance = sum(line.debit or 0 for line in journal_lines) - sum(
                line.credit or 0 for line in journal_lines
            )


class FkAccountCompany(Model):
    account = ManyToOne("Account", related_name="account_companies", on_delete="CASCADE")
    company = ManyToOne("Company", related_name="company_accounts", on_delete="CASCADE")
