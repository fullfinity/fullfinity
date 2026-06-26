from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import UserError


class CrmLeadSales(Model):
    """Extension of CrmLead to add sales order integration."""

    __inherit__ = "CrmLead"

    # === Sales Orders ===
    # Note: sale_orders OneToMany is automatically created by SaleOrderCrm.opportunity ManyToOne

    sale_order_count = Integer(
        description="Orders Count",
        calculate="compute_sale_order_count",
        store=False,
    )

    sale_order_total = Monetary(
        description="Total Sales",
        calculate="compute_sale_order_total",
        store=False,
        currency_field="company_currency",
    )

    # Related field for currency
    company_currency = ManyToOne(
        "Currency",
        related_name="crm_leads_sales_currency",
        description="Currency",
        related_field="company__currency",
        store=False,
        on_delete="SET NULL",
    )

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    @Model.calculate()
    async def compute_sale_order_count(self):
        """Count related sales orders."""
        for record in self:
            env = env_ctx.get()
            SaleOrder = get_model("SaleOrder")

            count = await SaleOrder.filter(opportunity=record.id).count()
            record.sale_order_count = count

    @Model.calculate()
    async def compute_sale_order_total(self):
        """Calculate total value of related sales orders."""
        for record in self:
            env = env_ctx.get()
            SaleOrder = get_model("SaleOrder")

            orders = await SaleOrder.filter(
                opportunity=record.id,
                state__in=["Confirmed", "Done"],
            ).all()

            total = sum(order.total or 0.0 for order in orders)
            record.sale_order_total = total

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_create_quotation(self):
        """Create a quotation from this opportunity."""
        if self.type != "Opportunity":
            raise UserError("Can only create quotations from opportunities.")

        env = env_ctx.get()
        SaleOrder = get_model("SaleOrder")

        await self.fetch_related("contact", "user", "team", "company")

        # Find default pricelist for the company
        pricelist = await SaleOrder.get_default_pricelist()

        # Create the quotation - create() always returns RecordList
        order_vals = dict(
            state="Quote",
            contact=self.contact.id if self.contact else None,
            opportunity=self.id,
            pricelist=pricelist.id if pricelist else None,
        )
        # Only include optional FK fields when non-None (passing None overrides required defaults)
        if self.company:
            order_vals["company"] = self.company.id
        if self.user:
            order_vals["user"] = self.user.id
        if self.team:
            order_vals["team"] = self.team.id
        order = await SaleOrder.create(**order_vals)

        # Return action to view the created quotation
        return await get_action(
            model="SaleOrder",
            record_id=order[0].id,
        )

    async def action_view_sale_orders(self):
        """View all sales orders for this opportunity."""
        return await get_action(
            identifier="sale_order_action",
            global_filter=f"Q(opportunity__eq={self.id})",
        )

    async def action_mark_won(self):
        """Mark the opportunity as won (called when order is confirmed)."""
        # Update stage to Won stage if available
        env = env_ctx.get()
        CrmStage = get_model("CrmStage")

        won_stage = await CrmStage.filter(is_won=True).first()
        if won_stage:
            await self.update(stage=won_stage.id)

        # Update probability to 100% (probability field exists on CrmLead)
        await self.update(probability=100)
