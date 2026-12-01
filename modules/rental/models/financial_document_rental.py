# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class FinancialDocumentRental(Model):
    """An invoice that bills a rental's periods tells the rental when it stops counting.

    What a period has been invoiced is read from the invoice lines that still stand, so a
    cancelled invoice or a deleted draft leaves its period to be billed again on its own. The
    rental has to hear of it, though: it records whether a bill is due (and when its billing
    is finished), and a rental already settled would otherwise go on reading Fully Invoiced
    with a period nobody is paying for."""

    __inherit__ = "FinancialDocument"

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        if "state" in vals:
            await cls._refresh_rental_billing([record.id for record in records])
        return result

    async def delete(cls, records):
        orders = await cls._rental_orders_billed([record.id for record in records])
        result = await super().delete(records)
        await cls._refresh_orders(orders)
        return result

    async def _refresh_rental_billing(cls, document_ids):
        await cls._refresh_orders(await cls._rental_orders_billed(document_ids))

    async def _refresh_orders(cls, orders):
        # A consequence of the accountant's action, not a rental edit: whoever cancels the
        # invoice need not hold rental rights.
        with elevate():
            for order in orders:
                await order._refresh_billing()

    async def _rental_orders_billed(cls, document_ids):
        """The rentals billed by the period that these documents charge or credit periods of."""
        if not document_ids:
            return []
        with elevate():
            order_ids = {
                link.rental_line.order_id
                for link in await get_model("FkRentalLineInvoiceLine").filter(
                    Q(invoice_line__financial_document__in=list(document_ids))
                    & Q(period_start__isnull=False)
                ).prefetch_related("rental_line").all()
                if link.rental_line
            }
            if not order_ids:
                return []
            return await get_model("RentalOrder").filter(
                Q(id__in=list(order_ids)) & Q(is_periodic=True)
            ).all()
