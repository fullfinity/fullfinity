from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class SaleOrderCrm(Model):
    """Extension of SaleOrder to add CRM/opportunity integration."""

    __inherit__ = "SaleOrder"

    # === CRM Links ===
    opportunity = ManyToOne(
        "CrmLead",
        related_name="sale_orders",
        description="Opportunity",
        on_delete="SET NULL",
        hint="CRM opportunity that generated this order",
    )
    team = ManyToOne(
        "SalesTeam",
        related_name="sale_orders",
        description="Sales Team",
        on_delete="SET NULL",
    )

    # =========================================================================
    # HOOKS
    # =========================================================================

    async def action_confirm(self):
        """Override to mark opportunity as won after confirmation."""
        # Call parent action_confirm
        result = await super().action_confirm()

        # Update opportunity if linked
        if self.opportunity:
            await self.fetch_related("opportunity")
            await self.opportunity.action_mark_won()

        return result
