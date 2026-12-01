# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class PurchaseOrderIntercompany(Model):
    """A purchase confirmed from another company of the database creates its draft
    quotation; cancelling the purchase cancels it."""

    __inherit__ = "PurchaseOrder"

    intercompany_order = Char(
        calculate="compute_intercompany_order",
        store=False,
        description="Inter-Company Order",
    )

    @Model.calculate()
    async def compute_intercompany_order(self):
        found = await get_model("IntercompanyOrderLink").describe(list(self), "Purchase Order")
        for record in self:
            record.intercompany_order = found.get(record.id)

    async def action_confirm(self):
        result = await super().action_confirm()
        await get_model("IntercompanyOrderLink").mirror_order(self, "Purchase Order")
        return result

    async def action_cancel(self):
        result = await super().action_cancel()
        await get_model("IntercompanyOrderLink").cancel_counterpart(self, "Purchase Order")
        return result

    async def action_open_intercompany_order(self):
        """Open the sale order on the other side of this purchase."""
        return await get_model("IntercompanyOrderLink").open_counterpart(self, "Purchase Order")
