from fullfinity.engine.base import *
from fullfinity.engine.utils import is_zero


class JournalEntryLine(Model):
    """
    Journal Entry Line - stores amounts in COMPANY BASE CURRENCY.

    Multi-currency accounting rules:
    - debit/credit: Always in company's base currency (for consistent reporting)
    - amount_currency: Original amount in document/transaction currency
    - currency: The currency of amount_currency (document currency)
    - company_currency: The company's base currency (for display formatting of debit/credit)

    Example: Invoice for 100 USD when company currency is EUR (rate 0.85):
    - amount_currency = 100 (USD)
    - currency = USD
    - debit or credit = 85 (EUR - company currency)
    - company_currency = EUR
    """

    _verbose_name = "Journal Entry Line"
    entry = ManyToOne(
        "JournalEntry",
        related_name="lines",
        required=True,
        description="Journal Entry",
        on_delete="CASCADE",
    )
    account = ManyToOne(
        "Account",
        related_name="journal_entry_lines",
        required=True,
        description="Account",
        on_delete="RESTRICT",
    )
    contact = ManyToOne(
        "Contact",
        related_name="journal_entry_lines",
        description="Contact",
        on_delete="SET NULL",
    )
    # debit/credit are in COMPANY BASE CURRENCY (not document currency)
    # This enables correct summation across multi-currency transactions
    debit = Monetary(
        description="Debit",
        default=0.0,
        currency_field="company_currency",
        hint="Amount in company base currency",
    )
    credit = Monetary(
        description="Credit",
        default=0.0,
        currency_field="company_currency",
        hint="Amount in company base currency",
    )
    label = Char(
        max_length=255,
        required=True,
        description="Label",
    )
    # Document/transaction currency (what the original invoice/payment was in)
    currency = ManyToOne(
        "Currency",
        related_name="journal_entry_lines",
        description="Document Currency",
        hint="Currency of the original transaction (amount_currency)",
        on_delete="SET NULL",
    )
    # Original amount in document currency (before conversion)
    amount_currency = Monetary(
        description="Amount in Document Currency",
        default=0.0,
        currency_field="currency",
        hint="Original amount in document currency (positive for debit, negative for credit)",
    )
    # Company's base currency (for formatting debit/credit)
    company_currency = ManyToOne(
        "Currency",
        related_name="company_currency_journal_entry_lines",
        description="Company Currency",
        related_field="entry__company_currency",
        hint="Company's base currency used for debit/credit amounts",
        on_delete="SET NULL",
    )
    company = ManyToOne(
        "Company",
        related_name="journal_entry_lines",
        description="Company",
        related_field="entry__company",
        on_delete="CASCADE",
    )
    entry_state = Selection(
        choices=["Draft", "Posted", "Cancelled"],
        description="Entry State",
        related_field="entry__state",
    )
    due_date = Date(
        description="Due Date",
        hint="Payment due date for receivable/payable lines",
    )

    # Tax linkage — set only on tax lines (NULL on revenue/expense/receivable
    # lines). Lets tax reports aggregate the exact tax and its taxable base per
    # period instead of guessing from the GL account.
    tax = ManyToOne(
        "Tax",
        related_name="journal_entry_lines",
        description="Tax",
        on_delete="SET NULL",
        hint="The tax this line represents (set on tax lines only)",
    )
    tax_base = Monetary(
        description="Tax Base",
        default=0.0,
        currency_field="company_currency",
        hint="Taxable base this tax was computed on, in company base currency (tax lines only)",
    )

    # Reconciliation tracking
    matched_debits = OneToMany(
        "Reconciliation",
        related_name="debit_line",
        description="Matched as Debit",
        clone=False,
    )
    matched_credits = OneToMany(
        "Reconciliation",
        related_name="credit_line",
        description="Matched as Credit",
        clone=False,
    )
    amount_residual = Float(
        description="Residual Amount",
        calculate="compute_amount_residual",
        store=True,
        default=0.0,
        hint="Unreconciled amount in company currency",
    )
    reconciled = Boolean(
        description="Reconciled",
        calculate="compute_amount_residual",
        store=True,
        default=False,
    )

    @Model.calculate(
        "debit",
        "credit",
        "matched_debits",
        "matched_debits__amount",
        "matched_credits",
        "matched_credits__amount",
    )
    async def compute_amount_residual(self):
        for record in self:
            await record.fetch_related("matched_debits", "matched_credits", "account", "company_currency")

            # Only compute for reconcilable accounts
            if not record.account or not record.account.reconcile:
                record.amount_residual = 0
                record.reconciled = False
                continue

            balance = (record.debit or 0) - (record.credit or 0)
            matched_debit_sum = sum(r.amount or 0 for r in (record.matched_debits or []))
            matched_credit_sum = sum(r.amount or 0 for r in (record.matched_credits or []))

            record.amount_residual = balance - matched_debit_sum + matched_credit_sum
            rounding = record.company_currency.rounding if record.company_currency else 0.01
            record.reconciled = is_zero(record.amount_residual, rounding=rounding)

    @Model.validate("debit", "credit")
    async def validate_amounts(self):
        """
        Validate debit and credit amounts:
        - Debit must be >= 0 (no negative debits)
        - Credit must be >= 0 (no negative credits)
        """
        debit = self.debit if self.debit is not None else 0
        credit = self.credit if self.credit is not None else 0

        if debit < 0:
            raise UserError("Debit amount cannot be negative")
        if credit < 0:
            raise UserError("Credit amount cannot be negative")
