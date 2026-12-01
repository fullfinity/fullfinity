# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class TransferDeferredCogs(Model):
    """Delivery-side recognition trigger: once a delivery is validated (and the sale
    lines' ``qty_delivered`` has synced), recognize Deferred COGS for any of its sale
    lines that were already invoiced — the invoice-before-delivery ordering. Runs after
    ``super().action_validate`` so the delivered quantity the recompute reads is current.
    """

    __inherit__ = "Transfer"

    async def action_validate(self):
        result = await super().action_validate()
        if self.state == "Done" and await self.get_sale_order():
            from ._recognition_engine import recognize_for_transfer

            await recognize_for_transfer(self)
        return result
