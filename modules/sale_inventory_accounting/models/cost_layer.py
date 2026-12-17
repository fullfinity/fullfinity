# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class CostLayerSaleInventoryAccounting(Model):
    """Route a sale-linked delivery's cost to Deferred COGS, and recognize it once the
    matching invoice exists.

    Two seams:

    1. ``_counterpart_account`` — for a *sale-linked* Delivery the counterpart facing
       Stock Valuation becomes the category's Deferred COGS account (an interim asset)
       instead of COGS. A delivery with no sale order (a manual issue, a sample) keeps the
       base behavior and expenses to COGS at shipment — there is no invoice to clear it.
       A sale-linked customer RETURN faces the same account, in the other direction.

    The invoice-before-delivery ordering (recognize when the goods finally ship) is driven
    from Transfer.action_validate — see transfer.py — because recognition needs the sale
    line's ``qty_delivered`` already synced, which happens as part of validation.

    Inert unless the company runs perpetual valuation (the base already gates on that).
    """

    __inherit__ = "CostLayer"

    async def _counterpart_account(cls, category, move_type, company_id, transfer_move=None):
        if transfer_move is not None and await cls._faces_deferred_cogs(move_type, transfer_move):
            with as_company(company_id):
                await category.fetch_related("deferred_cogs_account")
            acct = category.deferred_cogs_account
            if not acct:
                acct = await get_model("Account").resolve_role(
                    "deferred_cogs", company_id=company_id, required=True
                )
            return acct
        return await super()._counterpart_account(category, move_type, company_id, transfer_move)

    async def _after_recost(cls, company, moves):
        """A re-costed sale delivery (or customer return) changes the delivered unit cost
        its sale line recognizes cost of goods sold at. The move's own correction moved the
        difference between stock and Deferred COGS; recognition then catches up — the same
        idempotent recompute an invoice or a delivery runs — dated on the latest of the
        move's date and the line's last posted invoice, the period the cost was recognized
        in."""
        await super()._after_recost(company, moves)
        from ._recognition_engine import recognize_sale_line

        dates = {}  # sale line id -> entry date
        for move in moves:
            await move.fetch_related("transfer", "transfer__lines", "transfer__lines__sale_line")
            if not move.transfer:
                continue
            for line in move.transfer.lines or []:
                if not line.sale_line or line.product_variant_id != move.product_variant_id:
                    continue
                when = await company_date(move.move_date, company)  # the company's day of the move
                dates[line.sale_line.id] = max(dates.get(line.sale_line.id, when), when)
        for sale_line_id, when in sorted(dates.items()):
            invoiced = await get_model("FinancialDocumentLine").filter(
                sale_lines__id=sale_line_id, financial_document__state="Posted",
            ).values_list("financial_document__date", flat=True).all()
            latest = max((day for day in invoiced if day), default=None)
            await recognize_sale_line(sale_line_id, entry_date=max(when, latest) if latest else when)

    async def _faces_deferred_cogs(cls, move_type, transfer_move):
        """Whether this move's value faces Deferred COGS: a sale-linked delivery, or goods
        a customer sends back against that sale.

        A customer return is received on an ordinary inbound transfer (a ``Receipt``), so
        without this it was booked against GR/IR — a purchase liability for goods nobody
        bought. It reverses the delivery instead: back into stock out of Deferred COGS, and
        recognition (driven from the return's validation) unwinds whatever of it had already
        reached COGS.
        """
        if move_type == "Delivery":
            return await cls._is_sale_delivery(transfer_move)
        if move_type == "Receipt":
            await transfer_move.fetch_related("location_to")
            if not cls._holds_value(transfer_move.location_to):
                return False  # leaving stock: a vendor return, which unwinds GR/IR
            await transfer_move.fetch_related("transfer")
            # A purchase bought for a sale order carries that order's sale line too — it is
            # still a purchase, against GR/IR. Only goods coming BACK reverse the sale.
            return bool(transfer_move.transfer) and await transfer_move.transfer.is_customer_return()
        return False

    async def _is_sale_delivery(cls, transfer_move):
        await transfer_move.fetch_related("transfer")
        transfer = transfer_move.transfer
        if not transfer:
            return False
        return await transfer.get_sale_order() is not None
