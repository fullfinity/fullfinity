# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class FinancialDocumentSubscription(Model):
    """Links a generated invoice back to the subscription that produced it. The billing
    period it covers is the invoice's own supply period (`supply_date` → `supply_end_date`),
    which the printed invoice and the e-invoice state — never a second, subscription-only
    copy of the same two dates."""

    __inherit__ = "FinancialDocument"

    subscription = ManyToOne(
        "Subscription",
        related_name="invoices",
        description="Subscription",
        on_delete="SET NULL",
        clone=False,
    )
    # Raised by the subscription for a mid-period change (`Subscription._mint_proration_document`).
    # Its credit is the subscription's to place — on the invoice the change bills, as the change's
    # preview promised — not on the invoice its lines reverse (`_settle_against_reversed`).
    subscription_proration = Boolean(
        default=False, readonly=True, clone=False, description="Subscription Proration",
        hint="Raised for a change to the subscription during its period.",
    )

    async def _settle_against_reversed(self):
        """A proration credit names the invoice lines it gives back (for its citation and Stripe
        Tax), but is not their settlement: the subscription sets it against what the change bills
        (`Subscription._pay_from_credit`). Setting it against an unpaid earlier invoice instead
        would charge the card more now than the preview showed (#416)."""
        if self.subscription_proration:
            return None
        return await super()._settle_against_reversed()

    async def update(cls, records, **vals):
        """A subscription in dunning is back in good standing the moment its invoices are paid.

        `payment_status` is a stored calculated field, so a payment reconciling against the invoice
        — the customer paying through the link in the payment-failed email — reaches here. Without
        it the subscription stayed Past Due or Suspended (its workspace paused) until the next
        retry run, and that run used to count the paid invoice as one more failure.
        A subscription churned when its retries ran out is brought back the same way: paying is
        what the payment-failed and closing emails ask for.
        Idempotent: reported more than once for one payment, it finds the subscription current.
        """
        result = await super().update(records, **vals)
        if vals.get("payment_status") != "Paid":
            return result
        Subscription = get_model("Subscription")
        # Elevated: the payment usually arrives in the payer's own request — a portal or guest
        # session that may not write subscriptions. Restoring standing is the system reacting to a
        # settled invoice, not something the payer edits.
        with elevate():
            for sub_id in {record.subscription_id for record in records if record.subscription_id}:
                sub = await Subscription.filter(id=sub_id).first()
                if not sub or sub.billing_status not in ("Past Due", "Suspended"):
                    continue
                if await sub._unpaid_invoices():
                    continue   # an older invoice is still owed: dunning collects it
                # Back in good standing — and, churned for non-payment but not yet closed,
                # active again (Subscription._paid_up).
                await sub._paid_up()
        return result
