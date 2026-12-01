# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class SaleOrderDownPayment(Model):
    """Links a down-payment (prepayment) invoice to its sales order.

    A down-payment invoice bills the customer an advance against the order, posted to
    the down-payment liability account (not income). When the final/regular invoice is
    created, each posted-but-unapplied down payment is netted off it via a negative line
    to the same liability account, and marked `applied` so it is deducted exactly once.

    The netting is capped at what the invoice it lands on actually bills, so an advance
    larger than a partial invoice is consumed across several of them rather than turning
    one into a negative document — `applied_amount` carries how much has been used up,
    and `applied` only flips once the whole advance has been.
    """

    _verbose_name = "Sale Order Down Payment"
    _name_field = "order"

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
    applied_amount = Monetary(
        default=0.0,
        description="Applied Amount",
        currency_field="currency",
        hint="Untaxed amount of this advance already netted off an invoice.",
    )
    currency = ManyToOne(
        "Currency",
        related_name="sale_down_payments",
        related_field="order__currency",
        store=False,
        on_delete="SET NULL",
        description="Currency",
    )
