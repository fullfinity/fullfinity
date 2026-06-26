from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class ScrapOrderMrp(Model):
    """Extension of ScrapOrder to add manufacturing order link."""

    __inherit__ = "ScrapOrder"

    # Link to Manufacturing Order
    manufacturing_order = ManyToOne(
        "ManufacturingOrder",
        related_name="scrap_orders",
        description="Manufacturing Order",
        on_delete="SET NULL",
        hint="The manufacturing order this scrap originated from.",
    )

    @Model.ui_effect("manufacturing_order")
    async def on_manufacturing_order_change(self):
        """Auto-fill product and source location from MO."""
        if self.manufacturing_order:
            await self.fetch_related("manufacturing_order")
            mo = self.manufacturing_order
            await mo.fetch_related("product_variant", "production_location")

            if mo.product_variant:
                self.product_variant = mo.product_variant
                await mo.product_variant.fetch_related("product")
                if mo.product_variant.product:
                    await mo.product_variant.product.fetch_related("uom")
                    if mo.product_variant.product.uom:
                        self.uom = mo.product_variant.product.uom

            if mo.production_location:
                self.source_location = mo.production_location
