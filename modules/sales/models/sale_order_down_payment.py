from fullfinity.engine.base import *


class SaleOrderDownPayment(Model):
    """Links a down-payment (prepayment) invoice to its sales order.

    A down-payment invoice bills the customer an advance against the order, posted to
    the down-payment liability account (not income). When the final/regular invoice is
    created, each posted-but-unapplied down payment is netted off it via a negative line
    to the same liability account, and marked `applied` so it is deducted exactly once.
    """

    _verbose_name = "Sale Order Down Payment"

    order = ManyToOne(
        "SaleOrder",
        related_name="down_payments",
        required=True,
        on_delete="CASCADE",
        description="Sales Order",
    )
    invoice = ManyToOne(
        "FinancialDocument",
        related_name="sale_down_payment",
        required=True,
        on_delete="CASCADE",
        description="Down Payment Invoice",
    )
    applied = Boolean(
        default=False,
        description="Applied",
        hint="True once this down payment has been netted off a final invoice.",
    )
