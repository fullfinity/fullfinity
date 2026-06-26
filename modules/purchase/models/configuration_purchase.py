from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class ConfigurationPurchase(Model):
    """Extends Configuration with purchase-related settings."""

    __inherit__ = "Configuration"

    # Billing policy
    purchase_bill_policy = Selection(
        choices=["Ordered Quantities", "Received Quantities"],
        description="Purchase Billing Policy",
        hint="Controls how vendor bill quantities are determined",
        company_scoped=True,
        default="Ordered Quantities",
    )

    # Default terms and conditions for purchase orders
    purchase_terms_conditions = Text(
        description="Default Purchase Terms & Conditions",
        hint="Default terms and conditions displayed on printed purchase orders",
        company_scoped=True,
    )

    # Dropshipping
    purchase_use_dropship = Boolean(
        default=False,
        description="Dropshipping",
        hint="Allow vendors to ship directly to your customers",
    )

    async def action_save(self):
        """Override to handle dropship module install/uninstall."""
        env = env_ctx.get()
        Params = get_model("Params")

        # Get previous value before save
        prev_param = await Params.filter(name="purchase_use_dropship").first()
        prev_dropship = prev_param and prev_param.value == "true"
        new_dropship = self.purchase_use_dropship

        # Call parent save
        result = await super().action_save()

        # Handle module install/uninstall
        if prev_dropship != new_dropship:
            await self._handle_dropship_module_change(new_dropship)

        return result

    async def _handle_dropship_module_change(self, enabled):
        """Install or uninstall the sale_purchase module."""
        env = env_ctx.get()
        Module = get_model("Module")

        module = await Module.filter(identifier="sale_purchase").first()
        if not module:
            return

        with elevate():
            if enabled and module.state != "Installed":
                await module.immediate_install()
            elif not enabled and module.state == "Installed":
                await module.immediate_uninstall()
