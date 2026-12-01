# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class SaleOrderLineDeferredCogs(Model):
    """Per-sale-line Deferred COGS recognition state.

    Recognition is a property of the line's delivered-vs-invoiced position (like
    ``qty_delivered`` / ``qty_invoiced``), not of any one document, so it is tracked here
    rather than on an invoice line. Every trigger — delivery validate, invoice/credit-note
    post, and either's cancel — recomputes the target recognized amount and posts only the
    signed delta against these figures, which makes recognition idempotent, order-
    independent, and an exact reversal on cancel/credit.
    """

    __inherit__ = "SaleOrderLine"

    deferred_cogs_recognized_qty = Float(
        default=0.0,
        description="Deferred COGS Recognized Qty",
        hint="Quantity of this line whose delivered cost has been recognized from Deferred COGS to COGS.",
        precision="uom__rounding",
        suffix_field="uom",
    )
    deferred_cogs_recognized_amount = Monetary(
        default=0.0,
        currency_field="company__currency",
        description="Deferred COGS Recognized Amount",
        hint="Cost recognized from Deferred COGS to COGS for this line (company currency).",
    )
