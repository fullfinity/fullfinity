from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class ContactSales(Model):
    """Extension of Contact to add sales-specific fields."""

    __inherit__ = "Contact"

    # === Default Pricelist ===
    pricelist = ManyToOne(
        "Pricelist",
        related_name="customers",
        description="Pricelist",
        on_delete="SET NULL",
        hint="Default pricelist for this customer",
    )

    # === Sales Statistics ===
    sale_order_count = Integer(
        description="Orders Count",
        calculate="compute_sale_statistics",
        store=False,
    )

    total_sales = Monetary(
        description="Total Sales",
        calculate="compute_sale_statistics",
        store=False,
        currency_field="active_currency",
    )

    # Related field for currency
    active_currency = ManyToOne(
        "Currency",
        related_name="contacts_sales_currency",
        description="Currency",
        related_field="company__currency",
        store=False,
        on_delete="SET NULL",
    )

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    @Model.calculate()
    async def compute_sale_statistics(self):
        """Compute sales statistics for this customer."""
        for record in self:
            env = env_ctx.get()
            SaleOrder = get_model("SaleOrder")

            # Count orders
            count = await SaleOrder.filter(
                contact=record.id,
                state__in=["Confirmed", "Done"],
            ).count()
            record.sale_order_count = count

            # Calculate total sales
            orders = await SaleOrder.filter(
                contact=record.id,
                state__in=["Confirmed", "Done"],
            ).all()

            total = sum(order.total or 0.0 for order in orders)
            record.total_sales = total

    # =========================================================================
    # ACTIONS
    # =========================================================================

    @Model.method
    async def action_view_sale_orders(cls, records):
        """View all sales orders for this customer."""
        record = records[0]

        return await get_action(
            identifier="sale_order_action",
            global_filter=f"Q(contact__eq={record.id})",
        )

    @Model.method
    async def action_create_quote(cls, records):
        """Create a new quote for this customer."""
        record = records[0]

        env = env_ctx.get()
        SaleOrder = get_model("SaleOrder")
        Pricelist = get_model("Pricelist")

        await record.fetch_related("pricelist", "company")

        # Use customer's pricelist or fall back to company default
        pricelist = record.pricelist
        if not pricelist and record.company:
            pricelist = (
                await Pricelist.filter(
                    company=record.company,
                    active=True,
                )
                .order_by("sequence ASC")
                .first()
            )

        # Create the quote
        order = await SaleOrder.create(
            state="Quote",
            contact=record.id,
            pricelist=pricelist,
        )

        # Return action to view the created quote
        return await get_action(
            model="SaleOrder",
            record_id=order[0].id,
        )
