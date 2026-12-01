# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class SubscriptionChangePlanWizard(Model):
    """Transient wizard for staff to switch a subscription to another plan
    (tier) with an optional new seat quantity — proration is handled by
    action_change_plan."""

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
    quantity = Float(
        description="Quantity",
        default=1.0,
        hint="Seat count for the new plan's primary line (leave as-is to keep the current quantity)",
    )

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        context = context or {}
        sub_id = context.get("default_subscription") or context.get("active_id")
        if sub_id:
            Subscription = get_model("Subscription")
            sub = await Subscription.filter(id=sub_id).prefetch_related("recurring_plan", "lines").first()
            if sub:
                defaults["subscription"] = sub
                defaults["current_plan"] = sub.recurring_plan.name if sub.recurring_plan else ""
                # Prefill quantity from the current primary recurring line.
                for line in sorted(sub.lines or [], key=lambda l: (l.sequence, l.id)):
                    if line.charge_type == "Recurring":
                        defaults["quantity"] = line.quantity
                        break
        return defaults

    async def action_confirm(self):
        await self.fetch_related("subscription", "new_plan")
        if not self.subscription or not self.new_plan:
            raise UserError(t("Pick a plan to switch to."))
        await self.subscription.action_change_plan(self.new_plan.id, quantity=self.quantity)
        return {"type": "notify", "message": t("Plan changed."), "color": "green", "reload": True}
