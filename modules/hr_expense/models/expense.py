from fullfinity.engine.base import *
from datetime import date


class Expense(Model):
    """A single expense line on a report. `amount` is the net (pre-tax) value; an
    optional `tax` adds recoverable input tax, computed via the invoicing Tax engine."""

    _verbose_name = "Expense"
    _order_by = ["date DESC", "id DESC"]

    report = ManyToOne(
        "ExpenseReport",
        related_name="expense_lines",
        required=True,
        on_delete="CASCADE",
        description="Report",
    )
    description = Char(max_length=255, required=True, description="Description")
    category = ManyToOne(
        "ExpenseCategory",
        related_name="expenses",
        required=True,
        on_delete="RESTRICT",
        description="Category",
    )
    date = Date(default=lambda self: date.today(), description="Date")
    amount = Monetary(default=0.0, currency_field="currency", description="Amount (net)")
    tax = ManyToOne("Tax", related_name="expenses", on_delete="SET NULL", description="Tax")
    tax_amount = Monetary(
        default=0.0,
        currency_field="currency",
        store=True,
        calculate="compute_tax_amount",
        description="Tax",
    )
    total = Monetary(
        default=0.0,
        currency_field="currency",
        store=True,
        calculate="compute_total",
        description="Total",
    )
    payment_mode = Selection(
        choices=["Employee (to reimburse)", "Company"],
        default="Employee (to reimburse)",
        description="Paid By",
        hint="Employee = the company reimburses them; Company = paid on a company account.",
    )
    receipt = File(description="Receipt")
    currency = ManyToOne("Currency", related_name="expenses", on_delete="RESTRICT", description="Currency")
    company = ManyToOne(
        "Company",
        related_name="expenses",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )

    @Model.calculate("amount", "tax")
    async def compute_tax_amount(self):
        Tax = get_model("Tax")
        for record in self:
            await record.fetch_related("tax")
            if record.tax and record.amount:
                # totals_only: a tax with no distribution still shows an amount in the
                # UI; the distribution is only required at posting time.
                result = await Tax.compute_tax([record.tax], record.amount or 0.0, totals_only=True)
                record.tax_amount = round(result["total"], 2)
            else:
                record.tax_amount = 0.0

    @Model.calculate("amount", "tax_amount")
    async def compute_total(self):
        for record in self:
            record.total = round((record.amount or 0.0) + (record.tax_amount or 0.0), 2)
