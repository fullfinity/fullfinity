# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class RentalDeposit(Model):
    """Links a security-deposit document to its rental order.

    A deposit is real money held against damage/loss: it is charged to a deposit
    *liability* account (not income) when the goods go out, and refunded — net of
    any damage charged on return — when they come back. Tracking each charge and
    its refund here lets the order show what is held and settle it exactly once.
    """

    _verbose_name = "Rental Deposit"
    _name_field = "rental_order"

    # Freeze a fully-refunded deposit — once the security money is settled (net of any
    # damage charged on return) the held/refunded amounts and the charge/refund document
    # links are final and must not be re-edited. Only `state` stays writable; the refund
    # settlement flips state → Refunded while the record is still Held (pre-update state,
    # not yet frozen), so refund/refunded_amount need no exclusion. Settlement is all at
    # once — the whole deposit, net of damage — so there is no partly-refunded state.
    # Enforced backend + UI.
    _controlled_edits = [{
        "exclusions": ["state"],
        "condition": "Q(state__in=['Refunded'])",
    }]

    rental_order = ManyToOne(
        "RentalOrder",
        related_name="deposits",
        required=True,
        description="Rental Order",
        on_delete="CASCADE",
    )
    # The invoice that collected the deposit (charge) — a Customer Invoice posted
    # to the deposit liability account.
    invoice = ManyToOne(
        "FinancialDocument",
        related_name="rental_deposit_charges",
        description="Deposit Invoice",
        on_delete="SET NULL",
    )
    # The credit note that refunded it, once the item is returned.
    refund = ManyToOne(
        "FinancialDocument",
        related_name="rental_deposit_refunds",
        description="Deposit Refund",
        on_delete="SET NULL",
    )
    amount = Monetary(
        default=0.0,
        description="Amount Held",
        currency_field="currency",
    )
    refunded_amount = Monetary(
        default=0.0,
        description="Refunded",
        currency_field="currency",
    )
    state = Selection(
        choices=["Held", "Refunded"],
        # The column's width from when the choices included a longer one; narrowing it
        # gains nothing and would be a breaking retype.
        max_length=18,
        default="Held",
        description="Status",
    )
    currency = ManyToOne(
        "Currency",
        related_name="rental_deposits_currency",
        description="Currency",
        related_field="rental_order__currency",
        store=False,
        on_delete="SET NULL",
    )
