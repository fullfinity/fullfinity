from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class ReplenishmentRuleMrp(Model):
    """Extension of ReplenishmentRule to add Manufacture method."""

    __inherit__ = "ReplenishmentRule"

    replenish_method = Selection(
        choices=["Transfer", "Buy", "Manufacture"],
        default="Transfer",
        description="Replenishment Method",
    )

    manufacturing_bom = ManyToOne(
        "Bom",
        related_name="replenishment_rules",
        description="Bill of Materials",
        on_delete="SET NULL",
        hint="BOM to use for manufacturing replenishment. Leave empty to use default BOM.",
    )

    async def action_run_replenishment(self):
        """Override to handle Manufacture method."""
        await self.compute_suggested_qty()

        if self.suggested_qty <= 0:
            return None

        if self.replenish_method == "Manufacture":
            return await self._create_manufacturing_order()

        return await super().action_run_replenishment()

    async def _create_manufacturing_order(self):
        """Create a manufacturing order for replenishment."""
        env = env_ctx.get()
        MO = get_model("ManufacturingOrder")
        Bom = get_model("Bom")

        await self.fetch_related("product_variant", "warehouse", "manufacturing_bom")
        await self.product_variant.fetch_related("product")

        product = self.product_variant.product

        # Find BOM (variant-aware with template fallback)
        bom = self.manufacturing_bom
        if not bom:
            bom = await Bom.find_bom(product=product, product_variant=self.product_variant, type="Normal")

        if not bom:
            raise UserError(
                f"No manufacturing BOM found for '{product.name}'. "
                "Create a Normal BOM or select one on the replenishment rule."
            )

        # Create MO
        mo = await MO.create(
            product=product,
            product_variant=self.product_variant,
            bom=bom,
            quantity=self.suggested_qty,
            warehouse=self.warehouse,
            origin=f"Replenishment: {self.product_variant.display_name}",
        )

        # Auto-confirm
        await mo.action_confirm()

        return mo
