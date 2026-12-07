# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class PaymentDispute(Model):
    """A card payment the payer's bank is disputing, and what it booked.

    The disputed money leaves the account when the dispute opens, but the sale is not undone:
    the dispute may still be won. So the money moves to a clearing account (Disputed Payments),
    with the provider's dispute fee expensed, and stays there until the dispute closes — lost,
    it becomes a loss; won, it comes back to the bank. An inquiry, which takes no money, books
    nothing. (A chargeback used to be booked as a refund with a credit note the moment it
    opened, taking back the revenue and tax of a sale that was often defended successfully.)

    Written only by the transaction (`PaymentTransaction._apply_dispute`), never by hand.
    """

    _verbose_name = "Payment Dispute"
    _name_field = "gateway_reference"
    # `state` is the dispute's outcome as the provider reports it, written only by the
    # transaction; nobody edits a dispute, so nothing locks.
    _controlled_edits = []

    transaction = ManyToOne(
        "PaymentTransaction",
        related_name="disputes",
        required=True,
        on_delete="CASCADE",
        description="Transaction",
    )
    company = ManyToOne(
        "Company",
        related_name="payment_disputes",
        related_field="transaction__company",
        on_delete="CASCADE",
        description="Company",
    )
    currency = ManyToOne(
        "Currency",
        related_name="payment_disputes",
        related_field="transaction__currency",
        on_delete="SET NULL",
        description="Currency",
    )
    gateway_reference = Char(
        max_length=255,
        required=True,
        description="Provider Reference",
        hint="The provider's own id for this dispute",
    )
    date = Date(description="Opened", default=lambda self: company_today())
    state = Selection(
        choices=["Open", "Won", "Lost"],
        default="Open",
        required=True,
        description="Status",
    )
    amount = Monetary(
        required=True,
        description="Amount",
        currency_field="currency",
        hint="What the payer's bank took back while the dispute is decided",
    )
    fee = Monetary(
        description="Dispute Fee",
        currency_field="currency",
        default=0.0,
    )
    opening_entry = ManyToOne(
        "JournalEntry",
        related_name="payment_disputes_opened",
        on_delete="SET NULL",
        description="Withdrawal Entry",
    )
    closing_entry = ManyToOne(
        "JournalEntry",
        related_name="payment_disputes_closed",
        on_delete="SET NULL",
        description="Outcome Entry",
    )

    _unique_together = [("transaction", "gateway_reference")]
