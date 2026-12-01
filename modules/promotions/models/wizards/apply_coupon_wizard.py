# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ApplyCouponWizard(Model):
    """Wizard to apply a coupon or gift-card code to a sales order.

    Runs against a saved order, so the underlying ``action_apply_coupon`` can
    persist the application (attach the promotion, or create the gift-card
    payment record) — which an in-form ui_effect on an unsaved order cannot.
    """

    _verbose_name = "Apply Coupon"
    _transient = True

    # === Source ===
    order = ManyToOne(
        "SaleOrder",
        related_name="coupon_wizards",
        required=True,
        description="Sales Order",
        on_delete="CASCADE",
    )

    # === Input ===
    code = Char(
        max_length=50,
        required=True,
        description="Coupon / Gift Card Code",
        hint="Enter a discount coupon or gift card code",
    )

    async def action_confirm(self):
        """Apply the entered code to the order (auto-detects discount vs gift card)."""
        await self.fetch_related("order")
        if not self.order:
            raise UserError(t("No order to apply the code to."))

        # action_apply_coupon validates the code/state and raises a UserError on
        # any problem, which surfaces in the wizard as a toast.
        await self.order.action_apply_coupon(self.code)

        return {"type": "close", "reload": True}
