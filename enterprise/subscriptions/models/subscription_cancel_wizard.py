# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class SubscriptionCancelWizard(Model):
    """Transient wizard that captures the churn reason when a staff user cancels
    a subscription, so the reason is recorded at cancel time (and flows into the
    MRR-movement Churn event) rather than being classified after the fact."""

    _transient = True
    _verbose_name = "Cancel Subscription"

    subscription = ManyToOne(
        "Subscription",
        related_name="cancel_wizards",
        required=True,
        on_delete="CASCADE",
    )
    # Readonly context header so the user sees what they're cancelling.
    subscription_code = Char(max_length=64, description="Subscription", readonly=True)
    contact_name = Char(max_length=255, description="Customer", readonly=True)

    close_reason = ManyToOne(
        "SubscriptionCloseReason",
        related_name="cancel_wizards",
        required=True,
        description="Reason",
        on_delete="CASCADE",
    )
    note = Text(description="Note")

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        context = context or {}
        sub_id = context.get("default_subscription") or context.get("active_id")
        if sub_id:
            Subscription = get_model("Subscription")
            sub = await Subscription.filter(id=sub_id).prefetch_related("contact").first()
            if sub:
                defaults["subscription"] = sub
                defaults["subscription_code"] = sub.code
                defaults["contact_name"] = sub.contact.display_name if sub.contact else ""
        return defaults

    async def action_confirm(self):
        await self.fetch_related("subscription", "close_reason")
        sub = self.subscription
        if not sub:
            raise UserError(t("No subscription to cancel."))
        # Set the reason first so action_churn's MRR-movement log captures it.
        sub.close_reason = self.close_reason
        await sub.save()
        if self.note:
            # The reason the user typed is part of the cancellation — never dropped in silence.
            Message = get_model("Message")
            env = env_ctx.get()
            await Message.create(
                content=self.note,
                model="Subscription",
                document=sub.id,
                message_type="Note",
                author=env.user.contact if env.user else None,
            )
        await sub.action_churn()
        return {"type": "notify", "message": t("Subscription cancelled."), "color": "green", "reload": True}
