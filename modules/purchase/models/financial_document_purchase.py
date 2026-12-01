# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class FinancialDocumentPurchase(Model):
    """A debit note made by reversing a vendor bill bills back the same order lines."""

    __inherit__ = "FinancialDocument"

    async def _link_reversal_lines(self, reversal):
        """Linked, the order's billed quantity nets the debit note once it posts (posted
        debit notes subtract in `compute_qty_billed`), so a reversed bill's goods can be
        billed again through the order — as for a purchase return's debit note."""
        await super()._link_reversal_lines(reversal)
        copies = await get_model("FinancialDocumentLine").filter(
            financial_document=reversal.id, reversed_line__isnull=False
        ).prefetch_related("reversed_line", "reversed_line__purchase_lines").all()
        for copy in copies:
            for purchase_line in copy.reversed_line.purchase_lines or []:
                await purchase_line.update(bill_lines=[["link", copy.id]])
