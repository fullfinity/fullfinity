# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class SubscriptionChangeLineWizard(Model):
    """Change one recurring line's product and/or quantity from now on, showing what it bills
    before it is confirmed. The work is `Subscription.change_line`; the amount shown is
    `Subscription.preview_line_change`, which takes the same steps."""

    _transient = True
    _verbose_name = "Change Line"

    line = ManyToOne(
        "SubscriptionLine",
        related_name="change_line_wizards",
        required=True,
        description="Line",
        on_delete="CASCADE",
    )
    subscription = ManyToOne(
        "Subscription",
        related_name="change_line_wizards",
        description="Subscription",
        on_delete="CASCADE",
        related_field="line__subscription",
    )
    product = ManyToOne(
        "ProductVariant",
        related_name="change_line_wizards",
        required=True,
        description="Product",
        on_delete="CASCADE",
        filter="Q(sale_allowed=True)",
    )
    # The unit the quantity is asked in: the chosen product's, which the line takes when the
    # change is made — not the line's current one, which a product sold otherwise replaces.
    uom = ManyToOne(
        "UoM",
        related_name="change_line_wizards",
        description="Unit",
        on_delete="SET NULL",
        calculate="compute_uom",
        store=False,
    )
    quantity = Float(description="Quantity", default=1.0, precision="uom__rounding",
                     suffix_field="uom")
    currency = ManyToOne(
        "Currency",
        related_name="change_line_wizards",
        description="Currency",
        on_delete="SET NULL",
        related_field="line__subscription__currency",
    )
    amount_now = Monetary(
        description="Due Now",
        currency_field="currency",
        readonly=True,
        hint="Charged now for the rest of the period, tax included.",
    )
    credit_now = Monetary(
        description="Credited Now",
        currency_field="currency",
        readonly=True,
        hint="Credited now for the rest of the period, tax included. It is used on the next invoice.",
    )
    new_recurring_amount = Monetary(
        description="Each Period After",
        currency_field="currency",
        readonly=True,
        hint="The subscription's recurring amount once the change is made, before tax.",
    )

    @Model.calculate("line", "product", "product__product__uom")
    async def compute_uom(self):
        await self.fetch_related("line__uom", "product__product__uom")
        for wizard in self:
            template = wizard.product.product if wizard.product else None
            wizard.uom = template.uom if template else (wizard.line.uom if wizard.line else None)

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        context = context or {}
        line_id = context.get("default_line") or context.get("active_id")
        if line_id:
            line = await get_model("SubscriptionLine").filter(id=line_id).prefetch_related("product").first()
            if line:
                defaults["line"] = line
                defaults["product"] = line.product
                defaults["quantity"] = line.quantity
        return defaults

    @Model.ui_effect("product", "quantity")
    async def on_change_preview(self):
        """What the change bills, as it is being chosen."""
        await self.fetch_related("line", "line__subscription")
        if not (self.line and self.product and self.quantity and self.quantity > 0):
            return
        preview = await self.line.subscription.preview_line_change(
            self.line.id, product=self.product.id, quantity=self.quantity)
        self.amount_now = 0.0 if preview["is_credit"] else preview["amount_now"]
        self.credit_now = preview["amount_now"] if preview["is_credit"] else 0.0
        self.new_recurring_amount = preview["new_recurring_amount"]

    async def action_confirm(self):
        await self.fetch_related("line", "line__subscription", "product")
        outcome = await self.line.subscription.change_line(
            self.line.id, product=self.product.id, quantity=self.quantity)
        if outcome["pending"]:
            message = t("The change is under way. It is billed once it has been made.")
        else:
            message = t("Line changed.")
        return {"type": "notify", "message": message, "color": "green", "reload": True}
