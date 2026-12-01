# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class TransferIntercompany(Model):
    """A delivery to another company of the database fills in that company's receipt."""

    __inherit__ = "Transfer"

    async def action_validate(self):
        result = await super().action_validate()
        if self.state == "Done":
            await self.fetch_related("lines")
            sale_line_ids = {line.sale_line_id for line in (self.lines or []) if line.sale_line_id}
            if sale_line_ids:
                await get_model("IntercompanyOrderLink").fill_receipts(sale_line_ids, self.company_id)
        return result


class PurchaseOrderIntercompanyReceipts(Model):
    """A purchase order confirmed after its goods were already shipped gets a receipt that
    already says what was shipped."""

    __inherit__ = "PurchaseOrder"

    async def action_confirm(self):
        result = await super().action_confirm()
        Link = get_model("IntercompanyOrderLink")
        with elevate():
            link = await Link.filter(purchase_order=self.id).first()
        if link is None or not link.sale_company_id:
            return result
        await self.fetch_related("lines")
        pairs = await Link.counterpart_sale_line_ids(self.lines or [])
        if pairs:
            await Link.fill_receipts(set(pairs.values()), link.sale_company_id)
        return result


class IntercompanyOrderLinkReceipts(Model):
    __inherit__ = "IntercompanyOrderLink"

    async def fill_receipts(cls, sale_line_ids, sale_company_id):
        """Fill the buyer's open receipts with what the seller has shipped for these lines.

        For every sale line with a purchase line on the other side, the quantity delivered
        (per lot or serial number) is compared with what the buyer's receipts already hold —
        received, or already filled in — and only the difference is added, so running it again
        after a second delivery adds the second delivery and nothing else. It never removes
        anything the buyer has entered, and it never validates: the buyer checks the goods.
        """
        SaleOrderLine = get_model("SaleOrderLine")
        TransferLine = get_model("TransferLine")
        # The sale lines are the SELLING company's, readable only with it in force.
        with elevate(), as_company(sale_company_id):
            sale_lines = await SaleOrderLine.filter(id__in=list(sale_line_ids)).all()
        pairs = await cls.counterpart_purchase_line_ids(sale_lines)
        if not pairs:
            return
        by_id = {line.id: line for line in sale_lines}
        for sale_line_id, purchase_line_id in pairs.items():
            sale_line = by_id.get(sale_line_id)
            if sale_line is None:
                continue
            with elevate(), as_company(sale_company_id):
                shipped_rows = await TransferLine.filter(
                    sale_line=sale_line_id, transfer__state="Done", transfer__transfer_type__direction="Outbound",
                ).prefetch_related("lot", "uom").all()
                shipped = {}
                for row in shipped_rows:
                    key = row.lot.name if row.lot else (row.lot_name or None)
                    shipped.setdefault(key, []).append((row.done_qty, row.uom))
            # The purchase line is the BUYING company's, readable only with it in force; the
            # order link says which company that is.
            with elevate():
                link = await cls.filter(sale_order=sale_line.order_id).first()
            if link is None or not link.purchase_company_id:
                continue
            with elevate(), as_company(link.purchase_company_id):
                purchase_line = await get_model("PurchaseOrderLine").filter(
                    id=purchase_line_id,
                ).prefetch_related("uom").first()
                if purchase_line is None:
                    continue
                await cls._fill_receipt_lines(purchase_line, shipped)

    async def _fill_receipt_lines(cls, purchase_line, shipped):
        """Bring one purchase line's open receipt lines up to what was shipped (see above).
        Runs with the buying company in force."""
        TransferLine = get_model("TransferLine")
        rows = await TransferLine.filter(
            purchase_line=purchase_line.id, transfer__transfer_type__direction="Inbound",
            transfer__state__nin=["Cancelled"],
        ).prefetch_related("transfer", "lot", "uom").all()
        open_rows = [row for row in rows if row.transfer.state != "Done"]
        if not open_rows:
            return
        for key, parts in shipped.items():
            target = 0.0
            for qty, uom in parts:
                target += await uom.convert(qty, purchase_line.uom) if uom and purchase_line.uom and uom.id != purchase_line.uom_id else qty
            held = 0.0
            for row in rows:
                row_key = row.lot.name if row.lot else (row.lot_name or None)
                if row_key != key:
                    continue
                qty = row.done_qty
                if row.uom and purchase_line.uom and row.uom_id != purchase_line.uom_id:
                    qty = await row.uom.convert(qty, purchase_line.uom)
                held += qty
            need = target - held
            if need <= 1e-9:
                continue
            same = next((row for row in open_rows if (row.lot.name if row.lot else (row.lot_name or None)) == key), None)
            blank = next((row for row in open_rows if not row.lot and not row.lot_name and not row.done_qty), None)
            if same is not None:
                await same.update(done_qty=same.done_qty + await cls._in_row_uom(need, purchase_line, same))
            elif blank is not None:
                await blank.update(done_qty=await cls._in_row_uom(need, purchase_line, blank), lot_name=key)
            else:
                model_row = open_rows[0]
                await TransferLine.create(
                    transfer=model_row.transfer_id,
                    transfer_plan=model_row.transfer_plan_id,
                    product_variant=model_row.product_variant_id,
                    planned_qty=0.0,
                    done_qty=await cls._in_row_uom(need, purchase_line, model_row),
                    uom=model_row.uom_id,
                    lot_name=key,
                    description=model_row.description,
                    source_location=model_row.source_location_id,
                    dest_location=model_row.dest_location_id,
                    purchase_line=purchase_line.id,
                )

    async def _in_row_uom(cls, qty, purchase_line, row):
        """A quantity in the purchase line's unit, restated in a receipt row's own unit."""
        if row.uom and purchase_line.uom and row.uom_id != purchase_line.uom_id:
            return await purchase_line.uom.convert(qty, row.uom)
        return qty
