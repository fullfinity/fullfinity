# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class QualityCheckPurchase(Model):
    """Contributes the Return to Vendor disposition to a quality check.

    Base `quality` ships only the dispositions inventory alone can carry out, so the
    vendor-return route lives here — where both the check and the purchase order are
    present — instead of base hard-depending on purchase.
    """

    __inherit__ = "QualityCheck"

    _selection_add = {"disposition": ["Return to Vendor"]}

    async def action_apply_disposition(self):
        if self.disposition == "Return to Vendor":
            return await self.action_return_to_vendor()
        return await super().action_apply_disposition()

    async def action_return_to_vendor(self):
        """Send the failed goods back to the vendor that supplied them.

        Opens the purchase order's Return Items screen rather than minting the return
        outright: a vendor return issues a debit note against the bill, and a document with
        an accounting effect is never created as a side effect of a quality decision — the
        user commits it there.
        """
        order = await self._purchase_order_for_check()
        if not order:
            raise UserError(
                t(
                    "These goods have no purchase order behind them, so there is no vendor "
                    "to return them to. Scrap them instead, or return them from the order "
                    "they arrived on."
                )
            )
        return await order.action_return_items()

    async def _purchase_order_for_check(self):
        """The order the checked goods arrived on, via the receipt that generated the check."""
        await self.fetch_related("transfer")
        if not self.transfer:
            return None
        return await self.transfer.get_purchase_order()
