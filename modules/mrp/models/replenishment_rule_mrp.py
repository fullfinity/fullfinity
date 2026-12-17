# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class ReplenishmentRuleMrp(Model):
    """Extension of ReplenishmentRule to add Manufacture method."""

    __inherit__ = "ReplenishmentRule"

    manufacturing_bom = ManyToOne(
        "Bom",
        related_name="replenishment_rules",
        description="Bill of Materials",
        on_delete="SET NULL",
        hint="BOM to use for manufacturing replenishment. Leave empty to use default BOM.",
    )

    async def _raise(self, quantity):
        """Manufacture straight from the rule's bill of materials; every other method is
        the base's. A missing bill raises its UserError like any other unrunnable rule —
        the button shows it, the scheduled job keeps it on the rule, the Replenishment
        screen reports it."""
        if self.replenish_method != "Manufacture":
            return await super()._raise(quantity)
        self.suggested_qty = quantity
        # Elevated, as Buy's dispatch is: raising the order is the trusted side-effect of
        # running the rule, and whoever may run it (a stock manager) need not hold
        # Manufacturing.
        with elevate():
            return await self._create_manufacturing_order()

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
            bom = await Bom.find_production_bom(product=product, product_variant=self.product_variant)

        if not bom:
            raise UserError(
                t(
                    "No manufacturing BOM found for '{product}'. "
                    "Create a bill of materials for it, or select one on the replenishment rule.",
                    product=product.name,
                )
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
