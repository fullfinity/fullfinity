# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Purchase tender data migrations — hooks referenced by `data` ledger entries."""


async def rfq_lines_name_their_tender_line(env):
    """`data` id=3: every RFQ line a tender raised names the requirement line it asks for.

    The award used to find a vendor's price for a requirement line by product. Lines are now
    linked (`PurchaseOrderLine.tender_line`), so existing RFQs are linked the way the award
    used to read them: each product line of a tender's RFQ to the first requirement line of
    the same product not yet claimed on that RFQ, in requirement order. Runs once per database.
    """
    from fullfinity.engine.base import elevate, get_model

    with elevate():
        TenderLine = get_model("TenderLine")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        rfqs = await get_model("PurchaseOrder").filter(tender__isnotnull=True).all()
        requirement = {}
        for rfq in rfqs:
            if rfq.tender_id not in requirement:
                requirement[rfq.tender_id] = await TenderLine.filter(tender=rfq.tender_id).all()
            unclaimed = list(requirement[rfq.tender_id])
            rlines = await PurchaseOrderLine.filter(
                order=rfq.id, display_type="Product", tender_line__isnull=True
            ).order_by("sequence ASC", "id ASC").all()
            for rline in rlines:
                match = next((l for l in unclaimed if l.product_variant_id == rline.product_variant_id), None)
                if match:
                    unclaimed.remove(match)
                    await rline.update(tender_line=match.id)
