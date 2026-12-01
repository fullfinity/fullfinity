# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class TransferPurchaseVariance(Model):
    """Receipt-side trigger: validating a receipt recognizes the purchase price / FX
    variance for any vendor bills already posted against its PO lines. This is what makes
    a bill posted *before* its receipt reconcile — the bill-post trigger found no receipt
    layers then, so recognition happens here instead."""

    __inherit__ = "Transfer"

    async def action_validate(self):
        result = await super().action_validate()
        await self._reconcile_purchase_variance_on_receipt()
        return result

    async def _reconcile_purchase_variance_on_receipt(self):
        await self.fetch_related("transfer_type")
        # Only inbound receipts create the layers a bill reconciles against; returns are
        # recorded as Internal moves and post no variance.
        if not self.transfer_type or self.transfer_type.move_type != "Receipt" or self.is_return:
            return

        await self.fetch_related("lines")
        seen = set()
        po_lines = []
        for line in self.lines or []:
            await line.fetch_related("transfer_plan")
            plan = line.transfer_plan
            if not plan:
                continue
            await plan.fetch_related("purchase_line")
            po_line = plan.purchase_line
            if po_line and po_line.id not in seen:
                seen.add(po_line.id)
                po_lines.append(po_line)
        if not po_lines:
            return

        from ._variance_engine import reconcile_bill_line

        for po_line in po_lines:
            await po_line.fetch_related("bill_lines")
            for bill_line in po_line.bill_lines or []:
                await reconcile_bill_line(bill_line)
