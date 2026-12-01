# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class PaymentSales(Model):
    """Links a payment taken against an ORDER to that order.

    A customer can pay before any invoice exists — accepting a quote with Accept & Pay, or
    checking out in the webshop. The resulting Payment has a contact and a journal but
    nothing tying it to the order it paid for, so when the order is invoiced later there is
    nothing to reconcile against and the invoice reads as fully unpaid. This is that link,
    and `FinancialDocument.post` uses it to allocate the payment automatically.

    It lives in `sales` because `Payment` belongs to invoicing, which knows nothing about
    orders — the dependency runs one way.
    """

    __inherit__ = "Payment"

    sale_order = ManyToOne(
        "SaleOrder",
        related_name="payments",
        on_delete="SET NULL",
        description="Sales Order",
        hint="The order this payment was taken against, before it was invoiced. It is "
        "allocated automatically to invoices raised from that order.",
    )
