from fullfinity.engine.base import *
from datetime import date


class BankStatement(Model):
    _verbose_name = "Bank Statement"
    _order_by = ["date_to DESC", "id DESC"]

    name = Char(
        max_length=100,
        description="Name",
        required=True,
    )
    journal = ManyToOne(
        "Journal",
        related_name="bank_statements",
        required=True,
        on_delete="RESTRICT",
        description="Bank/Cash Account",
    )
    date_from = Date(
        description="Start Date",
        required=True,
    )
    date_to = Date(
        description="End Date",
        required=True,
    )
    opening_balance = Monetary(
        description="Opening Balance",
        currency_field="currency",
    )
    closing_balance = Monetary(
        description="Closing Balance",
        currency_field="currency",
    )
    computed_balance = Monetary(
        description="Computed Balance",
        currency_field="currency",
        calculate="calculate_computed_balance",
        store=True,
    )
    currency = ManyToOne(
        "Currency",
        related_name="bank_statements",
        on_delete="RESTRICT",
        description="Currency",
    )
    company = ManyToOne(
        "Company",
        related_name="bank_statements",
        required=True,
        on_delete="CASCADE",
        description="Company",
        default=lambda self: get_user_company(self),
    )
    state = Selection(
        choices=["Draft", "Processing", "Reconciled"],
        description="State",
        default="Draft",
        max_length=20,
    )
    lines = OneToMany(
        related_model="BankStatementLine",
        related_name="statement",
    )

    @Model.calculate("lines", "lines__amount", "opening_balance")
    async def calculate_computed_balance(self):
        await self.fetch_related("lines")
        total = sum(line.amount or 0 for line in (self.lines or []))
        self.computed_balance = (self.opening_balance or 0) + total

    @Model.ui_effect("journal")
    async def on_journal_change(self):
        if self.journal:
            await self.journal.fetch_related("currency")
            if self.journal.currency:
                self.currency = self.journal.currency

    async def action_start_processing(self):
        if self.state != "Draft":
            raise UserError("Only draft statements can be processed.")
        self.state = "Processing"
        await self.save()

    async def action_mark_reconciled(self):
        if self.state != "Processing":
            raise UserError("Only processing statements can be marked as reconciled.")

        await self.fetch_related("lines")
        unmatched = [line for line in (self.lines or []) if line.status == "Unmatched"]
        if unmatched:
            raise UserError(f"Cannot reconcile: {len(unmatched)} unmatched line(s) remaining.")

        self.state = "Reconciled"
        await self.save()

    async def action_reset_to_draft(self):
        if self.state == "Draft":
            raise UserError("Statement is already in draft.")
        self.state = "Draft"
        await self.save()
