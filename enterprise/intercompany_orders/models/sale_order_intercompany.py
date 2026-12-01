# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class SaleOrderIntercompany(Model):
    """A sale confirmed to another company of the database creates its draft purchase order;
    cancelling the sale cancels it."""

    __inherit__ = "SaleOrder"

    intercompany_order = Char(
        calculate="compute_intercompany_order",
        store=False,
        description="Inter-Company Order",
    )

    @Model.calculate()
    async def compute_intercompany_order(self):
        found = await get_model("IntercompanyOrderLink").describe(list(self), "Sale Order")
        for record in self:
            record.intercompany_order = found.get(record.id)

    async def action_confirm(self):
        result = await super().action_confirm()
        await get_model("IntercompanyOrderLink").mirror_order(self, "Sale Order")
        return result

    async def action_cancel(self):
        result = await super().action_cancel()
        await get_model("IntercompanyOrderLink").cancel_counterpart(self, "Sale Order")
        return result

    async def action_open_intercompany_order(self):
        """Open the purchase order on the other side of this sale."""
        return await get_model("IntercompanyOrderLink").open_counterpart(self, "Sale Order")
