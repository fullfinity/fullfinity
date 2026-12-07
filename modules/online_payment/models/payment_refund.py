# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class PaymentRefund(Model):
    """One refund of an online payment, and what it booked.

    A transaction is refunded in any number of parts up to what it captured, from the
    Refund button or reported by the provider (a refund made in its dashboard, a card
    chargeback). Each part is one of these: the money returned, the outgoing payment that
    records it, and the credit notes that take the sale back. The transaction's refunded
    total is the sum of them, and the provider's refund id is what keeps a refund reported
    twice — by the button and then by the provider's own notification — from being booked
    twice.

    Written only by the transaction (`PaymentTransaction._record_refund`), never by hand.
    """

    _verbose_name = "Payment Refund"
    _name_field = "transaction"
    # `state` is what the provider says became of the refund, written only by the transaction
    # (a refund that failed is reversed there) — no one edits a refund, so nothing locks.
    _controlled_edits = []

    transaction = ManyToOne(
        "PaymentTransaction",
        related_name="refunds",
        required=True,
        on_delete="CASCADE",
        description="Transaction",
    )
    company = ManyToOne(
        "Company",
        related_name="payment_refunds",
        related_field="transaction__company",
        on_delete="CASCADE",
        description="Company",
    )
    currency = ManyToOne(
        "Currency",
        related_name="payment_refunds",
        related_field="transaction__currency",
        on_delete="SET NULL",
        description="Currency",
    )
    date = Date(
        description="Date",
        default=lambda self: company_today(),
    )
    kind = Selection(
        choices=["Refund", "Chargeback"],
        default="Refund",
        required=True,
        description="Kind",
        hint="A refund is money we returned; a chargeback is money the payer's bank took back",
    )
    amount = Monetary(
        required=True,
        description="Amount",
        currency_field="currency",
        hint="What went back to the payer",
    )
    # The part of `amount` that returns the card surcharge (positive) or takes back the
    # payment-method discount (negative) the payer was charged, in the same proportion as
    # the payment carried it. The rest settles the document.
    adjustment_amount = Monetary(
        description="Surcharge / Discount Returned",
        currency_field="currency",
        default=0.0,
    )
    dispute_fee = Monetary(
        description="Dispute Fee",
        currency_field="currency",
        default=0.0,
    )
    # A refund is booked when it is made; the provider may still fail it later (the card was
    # closed, the bank sent it back). A failed refund's payment and credit notes are cancelled
    # and it no longer counts toward what was refunded.
    state = Selection(
        choices=["Succeeded", "Failed"],
        default="Succeeded",
        required=True,
        description="Status",
    )
    gateway_reference = Char(
        max_length=255,
        description="Provider Reference",
        hint="The provider's own id for this refund",
    )
    payment = ManyToOne(
        "Payment",
        related_name="online_refunds",
        on_delete="SET NULL",
        description="Refund Payment",
    )
    credit_notes = ManyToMany(
        "FinancialDocument",
        related_name="online_refunds",
        through="FkPaymentRefundCreditNote",
        description="Credit Notes",
    )

    # One refund of the provider's is booked once, whichever path reports it.
    _unique_together = [("transaction", "gateway_reference")]
