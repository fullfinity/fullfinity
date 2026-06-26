from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class ConfigurationAccounting(Model):
    """
    Extends Configuration with accounting-specific settings.
    """

    __inherit__ = "Configuration"

    # Feature toggles: install/uninstall optional accounting modules.
    accounting_use_assets = Boolean(
        default=False,
        description="Fixed Assets",
        hint="Track fixed assets and post depreciation to the general ledger.",
    )
    accounting_use_cost_centers = Boolean(
        default=False,
        description="Cost Centers",
        hint="Tag journal items with cost/profit centers to track profitability.",
    )
    accounting_use_budgets = Boolean(
        default=False,
        description="Budgets",
        hint="Plan budgets per cost center and track planned vs actual.",
    )

    fiscal_lock_date = Date(
        description="Lock Date",
        hint="Journal entries on or before this date cannot be posted or modified",
    )
    tax_lock_date = Date(
        description="Tax Lock Date",
        hint="Prevents posting entries affecting tax returns on or before this date",
    )

    async def action_save(self):
        """Install/uninstall optional accounting modules when their toggles flip."""
        Params = get_model("Params")

        async def _prev(name):
            p = await Params.filter(name=name).first()
            return bool(p and p.value == "true")

        prev_assets = await _prev("accounting_use_assets")
        prev_cost_centers = await _prev("accounting_use_cost_centers")
        prev_budgets = await _prev("accounting_use_budgets")

        result = await super().action_save()

        if prev_assets != bool(self.accounting_use_assets):
            await self._toggle_module("accounting_asset", self.accounting_use_assets)
        if prev_cost_centers != bool(self.accounting_use_cost_centers):
            await self._toggle_module("cost_center", self.accounting_use_cost_centers)
        if prev_budgets != bool(self.accounting_use_budgets):
            await self._toggle_module("accounting_budget", self.accounting_use_budgets)
        return result

    async def _toggle_module(self, identifier, enabled):
        Module = get_model("Module")
        module = await Module.filter(identifier=identifier).first()
        if not module:
            return
        with elevate():
            if enabled and module.state != "Installed":
                await module.immediate_install()
            elif not enabled and module.state == "Installed":
                await module.immediate_uninstall()
