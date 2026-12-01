# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class PurchaseOrderLineTender(Model):
    """Keep a tender vendor's status in step with the pricing of their RFQ.

    A quote arrives as prices on the RFQ's lines — typed by the buyer, or set by any other
    path that writes a line — so the line write is the one place every quote passes
    through. Each one asks `TenderVendor.refresh_quote_status` whether the vendor has now
    quoted (or, a price cleared, no longer has).
    """

    __inherit__ = "PurchaseOrderLine"

    # The requirement line this RFQ line asks the vendor to quote — how the award finds each
    # vendor's price for a line, and how a change to the requirement reaches the RFQs already
    # out (`Tender._revise_rfqs`). Matching by product instead could not tell two lines for
    # the same product apart. A copied RFQ belongs to no tender's comparison.
    tender_line = ManyToOne(
        "TenderLine",
        related_name="rfq_lines",
        description="Tender Line",
        on_delete="SET NULL",
        clone=False,
    )

    async def create(cls, records):
        result = await super().create(records)
        await get_model("TenderVendor").refresh_quote_status({line.order_id for line in result if line.order_id})
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        if "unit_price" in vals or "display_type" in vals:
            await get_model("TenderVendor").refresh_quote_status(
                {line.order_id for line in records if line.order_id}
            )
        return result

    async def delete(cls, records):
        order_ids = {line.order_id for line in records if line.order_id}
        result = await super().delete(records)
        await get_model("TenderVendor").refresh_quote_status(order_ids)
        return result
