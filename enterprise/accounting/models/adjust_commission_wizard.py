# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class AdjustCommissionWizard(Model):
    """Correct the payable amount of a computed commission.

    Commissions are generated automatically from invoices and are never edited
    directly. When the rule got it wrong, or the order was partially returned, a
    manager opens this wizard on the commission and enters the corrected payable
    amount. The wizard records the difference as a signed ``adjustment`` on the
    commission (positive to top up, negative to claw back) and keeps a reason —
    the original computed amount is preserved for audit.
    """

    _transient = True
    _verbose_name = "Adjust Commission"

    commission = ManyToOne(
        "Commission",
        related_name="adjust_wizards",
        required=True,
        on_delete="CASCADE",
        description="Commission",
    )
    computed_amount = Monetary(
        default=0.0,
        currency_field="commission__currency",
        readonly=True,
        description="Computed Commission",
        hint="What the commission plan calculated from the invoice.",
    )
    new_amount = Monetary(
        default=0.0,
        currency_field="commission__currency",
        required=True,
        description="Corrected Payable",
        hint="The amount that should actually be paid. Higher tops up, lower claws back.",
    )
    reason = Char(
        max_length=255,
        required=True,
        description="Reason",
        hint="Why the payable amount is being corrected (e.g. partial return, rule error).",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        """Seed the wizard from the commission being adjusted. The corrected
        payable pre-fills to the current net so opening it proposes no change."""
        defaults = await super()._default_get(context)
        if not context:
            return defaults

        commission_id = context.get("active_id") or context.get("default_commission")
        if commission_id:
            Commission = get_model("Commission")
            commission = await Commission.filter(id=commission_id).first()
            if commission:
                computed = commission.commission_amount
                defaults["commission"] = commission_id
                defaults["computed_amount"] = computed
                defaults["new_amount"] = computed + commission.adjustment
        return defaults

    async def action_apply(self):
        """Store the signed correction on the commission and close."""
        await self.fetch_related("commission")
        if not self.commission:
            raise UserError(t("No commission to adjust."))
        if self.commission.state in ["Paid", "Cancelled"]:
            raise UserError(
                t("A {state} commission can no longer be adjusted.", state=self.commission.state)
            )
        if not self.reason:
            raise ValidationError(t("Give a reason for the correction."))

        computed = self.commission.commission_amount
        adjustment = (self.new_amount) - computed

        await self.commission.update(adjustment=adjustment, adjustment_reason=self.reason)

        return {
            "type": "close",
            "reload": True,
            "notify": t("Commission corrected to {amount}.", amount=self.new_amount),
        }
