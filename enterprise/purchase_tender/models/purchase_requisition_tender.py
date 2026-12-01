# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class PurchaseRequisitionTender(Model):
    """Enterprise exit from a requisition: compete it instead of single-sourcing.

    Base ``action_create_order`` picks a supplier from the product list; this seeds a
    Tender from the same lines and lets the market decide (the vendor becomes the award
    outcome). Only available when purchase_tender is licensed + installed.
    """

    __inherit__ = "PurchaseRequisition"

    async def action_start_tender(self):
        await self.fetch_related("lines", "lines__product_variant", "lines__uom", "company", "currency")
        if self.state != "Draft":
            raise UserError("Only a draft requisition can start a tender.")
        product_lines = [l for l in (self.lines or []) if l.quantity and l.quantity > 0]
        if not product_lines:
            raise UserError("This requisition has no items to tender.")

        Tender = get_model("Tender")
        TenderLine = get_model("TenderLine")
        tender = await Tender.create(company=self.company, currency=self.currency, requisition=self.id)
        for line in product_lines:
            tl_vals = dict(
                tender=tender,
                product_variant=line.product_variant,
                quantity=line.quantity,
                target_price=line.estimated_price,
            )
            # The requisition's own wording and unit when it has them; otherwise the tender
            # line derives them from the product (TenderLine.compute_from_product).
            if line.description:
                tl_vals["description"] = line.description
            if line.uom:
                tl_vals["uom"] = line.uom
            await TenderLine.create(**tl_vals)

        return await get_action(identifier="purchase_tender_action", model="Tender", record_id=tender.id)
