# SPDX-License-Identifier: Apache-2.0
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

        # A confirmed order wins its opportunity. Confirming must not fail on how the
        # pipeline is set up, so a team with no Won stage still records the win (Mark Won,
        # a person's choice, refuses in that case instead).
        if self.opportunity:
            await self.fetch_related("opportunity")
            lead = self.opportunity
            await lead._record_win(await get_model("CrmStage").resolve_for_team(lead.team_id, is_won=True))

        return result
