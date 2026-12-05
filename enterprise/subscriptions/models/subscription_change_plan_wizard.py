# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from datetime import date

from fullfinity.engine.base import *


class SubscriptionChangePlanWizard(Model):
    """Move a subscription to another plan, now or when its period ends, showing what it bills
    before it is confirmed. The work is `Subscription.action_change_plan`; the amounts shown are
    `Subscription.preview_change`, which takes the same steps."""

    _transient = True
    _verbose_name = "Change Plan"

    subscription = ManyToOne(
        "Subscription",
        related_name="change_plan_wizards",
        required=True,
        on_delete="CASCADE",
    )
    current_plan = Char(max_length=255, description="Current Plan", readonly=True)
    new_plan = ManyToOne(
        "RecurringPlan",
        related_name="change_plan_wizards",
        required=True,
        description="New Plan",
        on_delete="CASCADE",
        filter="Q(active=True)",
    )
    timing = Selection(
        choices=["Now", "At Period End"],
        default="Now",
        required=True,
        description="When",
        hint="Now bills or credits the difference today. At Period End changes nothing until the "
        "current period ends, and the new plan starts with the next one.",
    )
    asks_quantity = Boolean(
        description="Has Per-Unit Lines",
        calculate="compute_asks_quantity",
        store=False,
    )
    # A count of what the plan's per-unit lines sell (users, licences): each line carries its own
    # unit, and they may differ, so the count has none.
    quantity = Float(
        description="Quantity",
        nullable=True,
        hint="The quantity of the new plan's lines priced per unit. Fixed fees keep the plan's.",
    )
    currency = ManyToOne(
        "Currency",
        related_name="change_plan_wizards",
        description="Currency",
        on_delete="SET NULL",
        related_field="subscription__currency",
    )
    amount_now = Monetary(
        description="Due Now",
        currency_field="currency",
        readonly=True,
        hint="Charged today, tax included.",
    )
    credit_now = Monetary(
        description="Credited Now",
        currency_field="currency",
        readonly=True,
        hint="Credited today, tax included. It is used on the next invoice.",
    )
    new_recurring_amount = Monetary(
        description="Each Period After",
        currency_field="currency",
        readonly=True,
        hint="The subscription's recurring amount on the new plan, before tax.",
    )
    takes_effect = Date(description="Takes Effect", readonly=True)
    next_billing_date = Date(description="Next Invoice", readonly=True)

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        context = context or {}
        sub_id = context.get("default_subscription") or context.get("active_id")
        if sub_id:
            sub = await get_model("Subscription").filter(id=sub_id).prefetch_related(
                "recurring_plan", "lines").first()
            if sub:
                defaults["subscription"] = sub
                defaults["current_plan"] = sub.recurring_plan.name if sub.recurring_plan else ""
                # The customer's current quantity: that of their lines priced per unit.
                defaults["quantity"] = sub.unit_quantity()
        return defaults

    @Model.calculate("new_plan")
    async def compute_asks_quantity(self):
        await self.fetch_related("new_plan", "new_plan__lines")
        for record in self:
            record.asks_quantity = bool(record.new_plan) and any(
                pl.per_unit and pl.charge_type == "Recurring" for pl in record.new_plan.lines or [])

    def _quantity_for_plan(self):
        """The quantity to send: only to a plan with lines priced per unit."""
        return self.quantity if self.asks_quantity and self.quantity else None

    @Model.ui_effect("new_plan", "quantity", "timing")
    async def on_change_preview(self):
        """What the change bills, as it is being chosen."""
        await self.fetch_related("subscription", "new_plan")
        if not (self.subscription and self.new_plan and self.timing):
            return
        await self.compute_asks_quantity()
        preview = await self.subscription.preview_change(
            self.new_plan.id, quantity=self._quantity_for_plan(), timing=self.timing)
        self.amount_now = 0.0 if preview["is_credit"] else preview["amount_now"]
        self.credit_now = preview["amount_now"] if preview["is_credit"] else 0.0
        self.new_recurring_amount = preview["new_recurring_amount"]
        self.takes_effect = _day(preview["takes_effect"])
        self.next_billing_date = _day(preview["next_billing_date"])

    async def action_confirm(self):
        await self.fetch_related("subscription", "new_plan")
        if not self.subscription or not self.new_plan:
            raise UserError(t("Pick a plan to switch to."))
        await self.compute_asks_quantity()
        outcome = await self.subscription.action_change_plan(
            self.new_plan.id, quantity=self._quantity_for_plan(), timing=self.timing)
        if outcome and outcome.get("scheduled"):
            message = t("The plan changes to {plan} when the current period ends.",
                        plan=self.new_plan.name)
        else:
            message = t("Plan changed.")
        return {"type": "notify", "message": message, "color": "green", "reload": True}


def _day(iso):
    return date.fromisoformat(iso) if iso else None
