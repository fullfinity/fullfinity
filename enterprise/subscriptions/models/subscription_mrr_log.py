# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class SubscriptionMrrLog(Model):
    """One row per MRR movement — written on every lifecycle/plan transition.

    This is the exact source for the MRR-movement waterfall and churn reporting
    (New / Expansion / Contraction / Churn / Reactivation), rather than a nightly
    recompute that can drift.
    """

    _verbose_name = "MRR Movement"
    _name_field = "subscription"
    _order_by = ["date DESC", "id DESC"]

    date = Date(description="Date", required=True, index=True)
    subscription = ManyToOne(
        "Subscription",
        related_name="mrr_logs",
        description="Subscription",
        on_delete="CASCADE",
    )
    contact = ManyToOne(
        "Contact",
        related_name="subscription_mrr_logs",
        description="Customer",
        on_delete="SET NULL",
        filter="Q(is_customer=True) & Q(entity_type__neq='Address')",
        searchable=True,
    )
    company = ManyToOne(
        "Company",
        related_name="subscription_mrr_logs",
        description="Company",
        on_delete="CASCADE",
    )
    currency = ManyToOne(
        "Currency",
        related_name="subscription_mrr_logs",
        description="Currency",
        on_delete="SET NULL",
        # Defaults to the company's own base currency — the amounts on this record are
        # held in it, and a blank leaves every Monetary here with no currency to render
        # or convert against. A caller that means another currency simply passes one.
        default=lambda self: get_user_company_currency(self),
    )
    event_type = Selection(
        choices=["New", "Expansion", "Contraction", "Churn", "Reactivation"],
        required=True,
        description="Movement",
    )
    mrr_delta = Monetary(
        description="MRR Change",
        default=0.0,
        currency_field="currency",
    )
    mrr_after = Monetary(
        description="MRR After",
        default=0.0,
        currency_field="currency",
    )
    close_reason = ManyToOne(
        "SubscriptionCloseReason",
        related_name="mrr_logs",
        description="Close Reason",
        on_delete="SET NULL",
    )

    async def create(cls, records):
        """A movement belongs to its subscription's company. Filled in when the caller left it
        blank — an import or seeded history row — because the Overview and every report keep to
        the selected companies: a movement with no company was counted by none of them, so
        historical MRR read as nothing at all."""
        Subscription = get_model("Subscription")
        for record in records:
            sub_ref = record.get("subscription")
            if record.get("company") or not sub_ref:
                continue
            sub_id = sub_ref if isinstance(sub_ref, int) else sub_ref.id
            sub = await Subscription.filter(id=sub_id).first()
            if sub and sub.company_id:
                record["company"] = sub.company_id
        return await super().create(records)

