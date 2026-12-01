# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class FinancialDocumentIntercompanyOrders(Model):
    """A bill created from another company's invoice is billed against the purchase order on
    the other side of the invoiced sale, so the order counts it as billed and nobody bills
    it a second time."""

    __inherit__ = "FinancialDocument"

    async def _intercompany_line_vals(self, line, receiver):
        vals, problem = await super()._intercompany_line_vals(line, receiver)
        if line.display_type != "Product":
            return vals, problem
        # The invoice's order lines are the SENDING company's: read them with it in force
        # (this runs with the receiving company's).
        with as_company(self.company_id):
            await line.fetch_related("sale_lines")
        pairs = await get_model("IntercompanyOrderLink").counterpart_purchase_line_ids(line.sale_lines or [])
        if not pairs:
            return vals, problem
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        # Only lines of the receiving company's own orders — the company in force here.
        lines = await PurchaseOrderLine.filter(
            id__in=list(set(pairs.values())), order__company=receiver.id,
        ).all()
        ids = [purchase_line.id for purchase_line in lines]
        if ids:
            vals["purchase_lines"] = [["link", ids]]
        return vals, problem
