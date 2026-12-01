# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class RemoveGiftCardWizard(Model):
    """Take a gift card (or a loyalty redemption) back off a quote.

    The totals block lists what each card paid; it is a summary, not a table with row
    actions, so taking one off is asked here: which of the cards applied to this order.
    """

    _verbose_name = "Remove Gift Card"
    _transient = True

    order = ManyToOne(
        "SaleOrder",
        related_name="remove_gift_card_wizards",
        required=True,
        description="Sales Order",
        on_delete="CASCADE",
    )
    # Only the cards applied to THIS order.
    gift_card = ManyToOne(
        "GiftCard",
        related_name="remove_wizards",
        required=True,
        description="Gift Card",
        on_delete="CASCADE",
        filter="Q(order_applications__order=order)",
    )

    async def action_confirm(self):
        await self.fetch_related("order")
        if not self.order:
            raise UserError(t("No order to take the gift card off."))
        await self.order.action_remove_gift_card(self.gift_card_id)
        return {"type": "close", "reload": True}
