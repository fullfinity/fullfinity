# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError, ValidationError


class GlobalDiscountWizard(Model):
    """Wizard to set (or clear) a document-level discount on a sales order.

    The discount lives on the order as `global_discount_type` + `global_discount`
    and is applied to the net subtotal by `SaleOrder._compute_global_discount_amount`.
    This wizard is the only place those two fields are edited — the order form shows
    only the resulting `total_discount`, not the raw controls.
    """

    _verbose_name = "Add Global Discount"
    _transient = True

    # === Source ===
    order = ManyToOne(
        "SaleOrder",
        related_name="global_discount_wizards",
        required=True,
        description="Sales Order",
        on_delete="CASCADE",
    )

    # The order's currency + current subtotal, shown for context. Read through the
    # order relation — resolved from `default_order` at wizard-open time.
    currency = ManyToOne(
        "Currency",
        related_name="global_discount_wizards",
        description="Currency",
        related_field="order__currency",
        store=False,
        on_delete="SET NULL",
    )
    order_subtotal = Monetary(
        description="Order Subtotal",
        currency_field="currency",
        related_field="order__subtotal",
        store=False,
        readonly=True,
    )

    # === Discount ===
    discount_type = Selection(
        choices=["Percentage", "Fixed"],
        default="Percentage",
        description="Discount Type",
        required=True,
    )
    percentage = Float(
        description="Discount %",
        hint="Percentage of the order subtotal to discount.",
    )
    amount = Monetary(
        description="Discount Amount",
        currency_field="currency",
        hint="Fixed amount to discount off the order subtotal.",
    )

    # =========================================================================
    # DEFAULTS — prefill from the order's current discount
    # =========================================================================

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context)
        if not context:
            return defaults

        order_id = context.get("active_id") or context.get("default_order")
        if not order_id:
            return defaults

        order = await get_model("SaleOrder").filter(id=order_id).first()
        if not order:
            return defaults

        # `currency` and `order_subtotal` are read-through related_fields, resolved by
        # the base _default_get from the `order` relation — no need to set them here.
        # Prefill with whatever discount is already set so re-opening the wizard
        # shows the current values instead of resetting to blank.
        current_type = order.global_discount_type or "Percentage"
        defaults["discount_type"] = current_type
        if current_type == "Fixed":
            defaults["amount"] = order.global_discount
        else:
            defaults["percentage"] = order.global_discount
        return defaults

    # =========================================================================
    # UI EFFECTS
    # =========================================================================

    @Model.ui_effect("discount_type")
    async def on_discount_type_change(self):
        """Clear the irrelevant input when switching type."""
        if self.discount_type == "Percentage":
            self.amount = None
        elif self.discount_type == "Fixed":
            self.percentage = None

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_apply(self):
        """Write the discount back onto the order."""
        await self.fetch_related("order")
        order = self.order
        if not order:
            raise UserError("No sales order specified.")
        if order.state not in ("Quote", "Sent"):
            raise UserError("A discount can only be changed while the order is a quotation.")

        if self.discount_type == "Percentage":
            if self.percentage is None or self.percentage <= 0:
                raise UserError("Enter a discount percentage greater than 0.")
            if self.percentage > 100:
                raise UserError("A percentage discount cannot exceed 100%.")
            value = self.percentage
        else:  # Fixed
            if self.amount is None or self.amount <= 0:
                raise UserError("Enter a discount amount greater than 0.")
            value = self.amount

        # Updating these two fields recomputes total_discount / total via
        # compute_totals' declared dependencies.
        await order.update(
            global_discount_type=self.discount_type,
            global_discount=value,
        )
        return {"type": "close", "reload": True}

    async def action_remove(self):
        """Clear any document-level discount from the order."""
        await self.fetch_related("order")
        order = self.order
        if not order:
            raise UserError("No sales order specified.")
        if order.state not in ("Quote", "Sent"):
            raise UserError("A discount can only be changed while the order is a quotation.")

        await order.update(global_discount_type=None, global_discount=0.0)
        return {"type": "close", "reload": True}
