from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class ProductMrp(Model):
    """Extension of Product with manufacturing fields."""

    __inherit__ = "Product"

    manufacturing_lead_time = Integer(
        default=0,
        description="Manufacturing Lead Time (days)",
        hint="Average number of days to manufacture this product.",
    )

    mo_count = Integer(
        default=0,
        description="Manufacturing Orders",
        calculate="compute_mo_count",
        store=False,
    )

    @Model.calculate()
    async def compute_mo_count(self):
        for record in self:
            if not record.id:
                record.mo_count = 0
                continue
            env = env_ctx.get()
            MO = get_model("ManufacturingOrder")
            record.mo_count = await MO.filter(product_variant__product__eq=record.id).count()

    async def action_view_boms(self):
        """View all BOMs for this product (Kit + Normal)."""
        return await get_action(
            identifier="mrp_bom_action",
            global_filter=f"Q(product__id__eq={self.id})",
        )

    async def action_view_manufacturing_orders(self):
        """View manufacturing orders for this product."""
        return await get_action(
            identifier="manufacturing_order_action",
            global_filter=f"Q(product_variant__product__id__eq={self.id})",
        )
