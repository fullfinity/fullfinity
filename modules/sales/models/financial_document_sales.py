# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

import logging

logger = logging.getLogger(__name__)


class FinancialDocumentSales(Model):
    """Allocates an order's prepayments to the invoice raised from it.

    A payment taken against an order (Accept & Pay on a quote, a webshop checkout) posts as
    an unallocated customer payment, because at that moment there is no invoice for it to
    settle. Invoicing the order later produced a document reading fully unpaid next to a
    credit sitting on the customer's account — correct in total, wrong on both documents,
    and only reconcilable by someone remembering to open the apply-credit wizard.

    Allocation happens at POST, not at creation: reconciliation matches journal-entry
    lines, and a draft invoice has no entry yet.
    """

    __inherit__ = "FinancialDocument"

    async def _link_reversal_lines(self, reversal):
        """A credit note made by reversing an invoice bills back the same order lines.

        Linked, the order's invoiced quantity nets the credit (posted credit notes subtract
        in `compute_qty_invoiced`), so a fully credited order can be invoiced again — and,
        under perpetual inventory, the cost of goods sold recognised for those lines is
        reversed with it, as for a return.
        """
        await super()._link_reversal_lines(reversal)
        copies = await get_model("FinancialDocumentLine").filter(
            financial_document=reversal.id, reversed_line__isnull=False
        ).prefetch_related("reversed_line", "reversed_line__sale_lines").all()
        for copy in copies:
            for sale_line in copy.reversed_line.sale_lines or []:
                await sale_line.update(invoice_lines=[["link", copy.id]])

    async def post(self):
        result = await super().post()
        await self._allocate_sale_order_prepayments()
        return result

    async def _source_sale_orders(self):
        """The orders this invoice was raised from, via its lines' order lines."""
        await self.fetch_related("lines", "lines__sale_lines", "lines__sale_lines__order")
        orders = {}
        for line in self.lines or []:
            for sale_line in line.sale_lines or []:
                if sale_line.order:
                    orders[sale_line.order.id] = sale_line.order
        return list(orders.values())

    async def _allocate_sale_order_prepayments(self):
        """Apply any unallocated payments taken against this invoice's source orders.

        Deliberately quiet and bounded: it applies what fits and stops when the invoice is
        settled, so a part-invoiced order leaves the remainder of a prepayment on account
        for the next invoice. Never raises — an invoice must post whether or not a
        prepayment can be matched, so a failure here is logged, not propagated.
        """
        if self.type != "Customer Invoice" or self.state != "Posted":
            return

        orders = await self._source_sale_orders()
        if not orders:
            return

        Payment = get_model("Payment")
        payments = (
            await Payment.filter(
                sale_order__in=[order.id for order in orders],
                state="Posted",
                type="Receive",
                partner_type="Customer",
            )
            .order_by("date ASC", "id ASC")
            .all()
        )

        for payment in payments:
            if float(self.total_due) <= 0:
                break
            try:
                # The invoice is being posted by a salesperson who is not an invoicing
                # user; allocating their customer's own prepayment is a trusted
                # consequence of that, not a separate authorization.
                with elevate():
                    await payment.apply_to_document(self)
            except Exception as e:
                logger.warning(
                    "Could not allocate payment %s to %s: %s",
                    payment.number or payment.id,
                    self.number or self.id,
                    e,
                )
