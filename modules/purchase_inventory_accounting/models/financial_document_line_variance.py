# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class FinancialDocumentLinePurchaseVariance(Model):
    """Per-bill-line reconciliation state for the purchase price / FX variance.

    Tracking on the line (not the PO line) keeps recognition idempotent across the
    bill-post and receipt-validate triggers and makes cancellation an exact reversal:
    the recognized quantity gates re-recognition, and the four booked amounts are the
    exact figures to back out.
    """

    __inherit__ = "FinancialDocumentLine"

    variance_reconciled_qty = Float(
        default=0.0,
        description="Variance Reconciled Qty",
        hint="Quantity of this bill line whose purchase price/FX variance has been booked.",
        precision="uom__rounding",
        suffix_field="uom",
    )
    variance_valuation_amount = Monetary(
        default=0.0,
        currency_field="company_currency",
        description="Variance Valuation Amount",
        hint="On-hand purchase-price variance revalued into inventory (company currency).",
    )
    variance_cogs_amount = Monetary(
        default=0.0,
        currency_field="company_currency",
        description="Variance COGS Amount",
        hint="Purchase-price variance on goods already sold, expensed to cost of sales "
        "(company currency).",
    )
    variance_ppv_amount = Monetary(
        default=0.0,
        currency_field="company_currency",
        description="Purchase Price Variance Amount",
        hint="Purchase-price variance on goods held at their standard cost, booked to the "
        "Purchase Price Variance account (company currency).",
    )
    variance_fx_amount = Monetary(
        default=0.0,
        currency_field="company_currency",
        description="Variance FX Amount",
        hint="Exchange-rate variance booked to P&L (company currency).",
    )
    # On a debit note made by reversing a bill: how much of the reversed bill line it took
    # back, in stock units. The bill line's quantity still open for matching is its own less
    # what it has matched and what its posted reversals took back — so a reversed bill's
    # goods can be matched by the next bill instead.
    variance_reversed_qty = Float(
        default=0.0,
        description="Variance Reversed Qty",
        hint="Quantity of the reversed bill line this debit note line took back.",
        precision="uom__rounding",
        suffix_field="uom",
    )
