from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError


class AddShippingWizard(Model):
    """Wizard to add or change shipping method on a sales order."""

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

        if order.currency:
            defaults["currency"] = {
                "id": order.currency.id,
                "symbol": order.currency.symbol,
                "position": order.currency.position,
                "rounding": float(order.currency.rounding) if order.currency.rounding else 0.01,
            }

        # Pre-select current shipping method if one exists
        if order.shipping_method:
            defaults["shipping_method"] = order.shipping_method.id
            price = await order.shipping_method.get_shipping_price(order)
            defaults["shipping_price"] = price

        return defaults

    @Model.ui_effect("shipping_method")
    async def on_shipping_method_change(self):
        """Recalculate shipping price when method changes."""
        if not self.shipping_method:
            self.shipping_price = 0
            return

        await self.fetch_related("shipping_method", "order")
        if self.order:
            self.shipping_price = await self.shipping_method.get_shipping_price(self.order)
        else:
            self.shipping_price = self.shipping_method.fixed_price or 0

    async def action_confirm(self):
        """Apply shipping method to the order."""
        if not self.order or not self.shipping_method:
            raise UserError("Please select a shipping method.")

        await self.fetch_related("order", "order__lines", "shipping_method", "shipping_method__product")

        order = self.order
        method = self.shipping_method

        # Calculate shipping price
        shipping_price = await method.get_shipping_price(order)

        # Get the product's default variant for the line
        product_variant = None
        if method.product:
            await method.product.fetch_related("variants")
            variants = method.product.variants or []
            if variants:
                product_variant = variants[0]

        # Remove existing shipping line(s)
        SaleOrderLine = get_model("SaleOrderLine")
        for line in order.lines or []:
            if line.is_shipping_line:
                await line.delete()

        # Create new shipping line
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            is_shipping_line=True,
            product_variant=product_variant.id if product_variant else None,
            description=method.name,
            quantity=1.0,
            unit_price=shipping_price,
            discount=0.0,
            sequence=9999,
        )

        # Set shipping method on order
        await order.update(shipping_method=method.id)

        return {"type": "close", "reload": True}
