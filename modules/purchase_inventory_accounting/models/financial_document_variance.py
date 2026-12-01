# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class FinancialDocumentPurchaseVariance(Model):
    """Recognize (on post) and reverse (on cancel) the vendor-bill purchase price / FX
    variance. Recognition is also triggered from the receipt side (see Transfer), so a
    bill posted before its receipt still reconciles when the goods arrive."""

    __inherit__ = "FinancialDocument"

    async def post(self):
        # super() runs the base posting AND inventory_accounting's GR/IR retarget, so the
        # bill's Dr GR/IR leg already exists by the time we reconcile.
        result = await super().post()
        if self.type in ("Vendor Bill", "Debit Note"):
            from ._variance_engine import reconcile_bill_line

            await self.fetch_related("lines")
            for line in self.lines or []:
                await reconcile_bill_line(line)
        return result

    async def cancel(self):
        # Back out any variance we booked before the bill's own GL unwinds, so GR/IR and
        # inventory return to where they were.
        if self.type in ("Vendor Bill", "Debit Note"):
            from ._variance_engine import reverse_bill_line

            await self.fetch_related("lines")
            for line in self.lines or []:
                await reverse_bill_line(line)
        return await super().cancel()
