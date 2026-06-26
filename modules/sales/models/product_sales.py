from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class FkProductOptional(Model):
    """Junction table for ProductVariant optional products."""

    _verbose_name = "Product Optional Link"

    product = ManyToOne(
        "ProductVariant",
        related_name="optional_product_links",
        required=True,
        on_delete="CASCADE",
    )
    optional_product = ManyToOne(
        "ProductVariant",
        related_name="suggested_for_links",
        required=True,
        on_delete="CASCADE",
    )
    sequence = Integer(
        default=10,
        description="Sequence",
    )


class ProductSales(Model):
    """Extension of ProductVariant to add sales-specific fields."""

    __inherit__ = "ProductVariant"

    # === Sales Description ===
    sale_description = Text(
        description="Sales Description",
        hint="Description shown on sales orders. If empty, product name is used.",
    )

    # === Optional Products (Cross-sell) ===
    optional_products = ManyToMany(
        "ProductVariant",
        through="FkProductOptional",
        related_name="suggested_for",
        description="Optional Products",
        hint="Products to suggest when this product is added to a quote",
    )

    # === Sales Statistics ===
    sales_count = Integer(
        description="Sales Count",
        calculate="compute_sales_count",
        store=False,
    )

    total_qty_sold = Float(
        description="Total Qty Sold",
        calculate="compute_sales_count",
        store=False,
    )

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    @Model.calculate()
    async def compute_sales_count(self):
        """Compute sales statistics for this product."""
        for record in self:
            env = env_ctx.get()
            SaleOrderLine = get_model("SaleOrderLine")

            # Count sales lines
            count = await SaleOrderLine.filter(
                product_variant=record.id,
                order__state__in=["Confirmed", "Done"],
            ).count()
            record.sales_count = count

            # Calculate total quantity sold
            lines = await SaleOrderLine.filter(
                product_variant=record.id,
                order__state__in=["Confirmed", "Done"],
            ).all()

            total_qty = sum(line.quantity or 0.0 for line in lines)
            record.total_qty_sold = total_qty

    # =========================================================================
    # ACTIONS
    # =========================================================================

    @Model.method
    async def action_view_sales(cls, records):
        """View all sales orders containing this product."""
        record = records[0]

        env = env_ctx.get()
        SaleOrderLine = get_model("SaleOrderLine")

        # Get order IDs
        lines = (
            await SaleOrderLine.filter(
                product_variant=record.id,
            )
            .prefetch_related("order")
            .all()
        )

        order_ids = list(set(line.order.id for line in lines if line.order))

        if not order_ids:
            raise UserError("No sales orders found for this product.")

        return await get_action(
            identifier="sale_order_action",
            global_filter=f"Q(id__in={order_ids})",
        )
