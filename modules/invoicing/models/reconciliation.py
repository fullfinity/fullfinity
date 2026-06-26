from fullfinity.engine.base import *
from datetime import date as date_type


class Reconciliation(Model):
    _verbose_name = "Reconciliation"

    debit_line = ManyToOne(
        "JournalEntryLine",
        related_name="matched_debits",
        required=True,
        description="Debit Line",
        on_delete="CASCADE",
    )
    credit_line = ManyToOne(
        "JournalEntryLine",
        related_name="matched_credits",
        required=True,
        description="Credit Line",
        on_delete="CASCADE",
    )
    amount = Monetary(
        description="Reconciled Amount",
        required=True,
        currency_field="currency",
    )
    currency = ManyToOne(
        "Currency",
        related_name="reconciliations",
        description="Currency",
        on_delete="SET NULL",
    )
    exchange_rate = Float(
        description="Exchange Rate at Reconciliation",
        default=1.0,
        precision=10,
        hint="Rate used when reconciling multi-currency transactions",
    )
    date = Date(
        description="Reconciliation Date",
        default=date_type.today,
    )
    state = Selection(
        choices=["Matched"],
        description="State",
        default="Matched",
    )

    @Model.validate("amount")
    async def validate_amount(self):
        """Ensure reconciliation amount is positive."""
        if self.amount is not None and self.amount <= 0:
            raise UserError("Reconciliation amount must be greater than zero.")

    async def unlink(self):
        """Unlink and delete this reconciliation."""
        await self.delete()
