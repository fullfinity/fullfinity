# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ContactCampaign(Model):
    """Additive campaign view onto Contact. Consent itself lives in ``ListSubscription`` /
    ``SuppressionList`` — never duplicated as a stored boolean here — so ``is_suppressed`` is
    computed on read from the global suppression list by email, and ``list_subscriptions`` is
    the navigable membership relation (its `related_name` is declared on ListSubscription)."""

    __inherit__ = "Contact"

    is_suppressed = Boolean(calculate="_compute_is_suppressed", store=False, description="Email Suppressed")

    @Model.calculate("email")
    async def _compute_is_suppressed(self):
        SuppressionList = get_model("SuppressionList")
        for record in self:
            if not record.email:
                record.is_suppressed = False
                continue
            record.is_suppressed = await SuppressionList.filter(
                email=record.email.strip().lower(), active=True
            ).exists()
