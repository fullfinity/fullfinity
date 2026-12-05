# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class RefundPaymentWizard(Model):
    """Give back all or part of an online payment.

    Opened from the transaction, or from the accounting payment it recorded. The refund
    goes to the payer through the provider and is booked by the transaction
    (`PaymentTransaction.action_refund`); this only asks how much.
    """

    _transient = True
    _verbose_name = "Refund Payment"

    transaction = ManyToOne(
        "PaymentTransaction",
        related_name="refund_wizards",
        required=True,
        description="Transaction",
        on_delete="CASCADE",
    )
    currency = ManyToOne(
        "Currency",
        related_name="refund_payment_wizards",
        description="Currency",
        on_delete="SET NULL",
    )
    captured = Monetary(
        description="Paid",
        currency_field="currency",
        readonly=True,
    )
    refundable = Monetary(
        description="Not Refunded Yet",
        currency_field="currency",
        readonly=True,
    )
    amount = Monetary(
        required=True,
        description="Amount to Refund",
        currency_field="currency",
        hint="Goes back to the payer through the payment provider. The rest can be refunded later.",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context)
        transaction = defaults.get("transaction")
        if not transaction:
            return defaults
        await transaction.fetch_related("currency")
        refundable = await transaction.refundable_amount()
        defaults["currency"] = transaction.currency
        defaults["captured"] = transaction.amount
        defaults["refundable"] = refundable
        defaults["amount"] = refundable
        return defaults

    async def action_confirm(self):
        """Refund the amount through the provider and book it."""
        await self.fetch_related("transaction")
        return await self.transaction.action_refund(self.amount)
