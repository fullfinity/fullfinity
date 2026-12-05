# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.base import *


class PaymentOnline(Model):
    """The accounting payment's way back to the online transaction behind it.

    A payment received online is recorded by its transaction, and refunded through it: the
    money goes back to the card only by asking the provider. Cancelling the payment changes
    the books and returns nothing, so the payment says where it came from and offers the
    refund itself.
    """

    __inherit__ = "Payment"

    online_transaction = ManyToOne(
        "PaymentTransaction",
        related_name="payment_views",
        description="Online Payment",
        calculate="compute_online_transaction",
        store=False,
        on_delete="SET NULL",
        hint="The online payment this records — received through it, or refunded through it",
    )
    online_refundable = Boolean(
        description="Refundable Online",
        calculate="compute_online_transaction",
        store=False,
    )

    @Model.calculate()
    async def compute_online_transaction(self):
        ids = [record.id for record in self if record.id]
        received, refunded = {}, {}
        if ids:
            # Elevated: it answers only WHICH transaction, and the button it drives is
            # gated to the people who may open one.
            with elevate():
                for txn in await get_model("PaymentTransaction").filter(payment__in=ids).all():
                    received.setdefault(txn.payment_id, txn)
                for refund in await get_model("PaymentRefund").filter(payment__in=ids).prefetch_related(
                    "transaction"
                ).all():
                    refunded.setdefault(refund.payment_id, refund.transaction)
        for record in self:
            txn = received.get(record.id) or refunded.get(record.id)
            record.online_transaction = txn
            record.online_refundable = bool(
                record.id in received
                and record.state == "Posted"
                and txn.state in ("Captured", "Partially Refunded")
            )

    async def action_view_online_transaction(self):
        """Open the online payment this payment records."""
        if not self.online_transaction:
            raise UserError(t("This payment was not made online."))
        return await get_action(model="PaymentTransaction", record_id=self.online_transaction.id)

    async def action_refund_online(self):
        """Give the money back to the payer through the payment provider."""
        if not self.online_refundable:
            raise UserError(t("Only a payment received online, and not refunded yet, can be refunded here."))
        return await self.online_transaction.action_open_refund()
