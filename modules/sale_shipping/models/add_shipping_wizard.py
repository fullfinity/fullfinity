# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.exceptions import UserError


class AddShippingWizard(Model):
    """Wizard to add or change the shipping method on a sales order."""

    _verbose_name = "Add Shipping"
    _transient = True

    # === Source ===
    order = ManyToOne(
        "SaleOrder",
        related_name="shipping_wizards",
        required=True,
        description="Sales Order",
        on_delete="CASCADE",
    )

    # === Shipping Selection ===
    shipping_method = ManyToOne(
        "ShippingMethod",
        related_name="shipping_wizards",
        required=True,
        description="Shipping Method",
        on_delete="CASCADE",
    )

    # === Computed Price ===
    shipping_price = Monetary(
        description="Shipping Cost",
        readonly=True,
        currency_field="currency",
    )
    currency = ManyToOne(
        "Currency",
        related_name="add_shipping_wizards",
        on_delete="SET NULL",
        store=False,
        related_field="order__currency",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context)
        if not context:
            return defaults

        order_id = context.get("default_order")
        if not order_id:
            return defaults

        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.filter(id=order_id).first()
        if not order:
            return defaults

        await order.fetch_related("shipping_method", "currency")
        defaults["order"] = order_id

        # Assign the record: serialize() renders it with the symbol/position/rounding the
        # Monetary widget needs. A hand-built dict is rejected by the M2O setter.
        if order.currency:
            defaults["currency"] = order.currency

        # Pre-select current shipping method if one exists
        if order.shipping_method:
            defaults["shipping_method"] = order.shipping_method.id
            inputs = await order._shipping_pricing_inputs()
            defaults["shipping_price"] = await order.shipping_method.compute_shipping_price(**inputs)

        return defaults

    @Model.ui_effect("shipping_method")
    async def on_shipping_method_change(self):
        """Recalculate shipping price when method changes."""
        if not self.shipping_method:
            self.shipping_price = 0
            return

        await self.fetch_related("shipping_method", "order")
        if self.order:
            inputs = await self.order._shipping_pricing_inputs()
            self.shipping_price = await self.shipping_method.compute_shipping_price(**inputs)
        else:
            # No order to measure yet — price the method against zeroed inputs rather
            # than reading `fixed_price`, which only means anything for a fixed method.
            self.shipping_price = await self.shipping_method.compute_shipping_price()

    async def action_confirm(self):
        """Apply shipping method to the order."""
        if not self.order or not self.shipping_method:
            raise UserError("Please select a shipping method.")

        await self.fetch_related("order", "shipping_method")
        await self.order.apply_shipping_method(self.shipping_method)

        return {"type": "close", "reload": True}
