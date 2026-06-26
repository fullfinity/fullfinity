from fullfinity.engine.base import *


class TransferMrp(Model):
    """Extension of Transfer to add manufacturing procurement."""

    __inherit__ = "Transfer"

    async def _dispatch_supply_action(self, step, product, plans):
        """Handle the 'Manufacture' action; defer everything else upstream."""
        if step.action == "Manufacture":
            return await self._procure_manufacture(product, plans, step)
        return await super()._dispatch_supply_action(step, product, plans)

    async def _procure_manufacture(self, product, plans, route_step):
        """Create Manufacturing Order from demand for 'On Order' products.

        Receives transfer plans (not lines) so procurement works even when
        there's no stock to reserve.
        """
        ManufacturingOrder = get_model("ManufacturingOrder")
        Bom = get_model("Bom")

        # Use the first plan's variant (plans are grouped by product)
        product_variant = plans[0].product_variant if plans else None

        bom = await Bom.find_bom(product=product, product_variant=product_variant, type="Normal")
        if not bom:
            raise UserError(
                f"Product '{product.name}' is set to 'On Order' + Manufacture but has no Bill of Materials. "
                f"Create a BOM for this product first."
            )

        total_qty = sum(plan.quantity or 0 for plan in plans)
        if total_qty <= 0:
            return

        await self.fetch_related("company")

        await product.fetch_related("uom")

        mo = await ManufacturingOrder.create(
            product_variant=product_variant,
            bom=bom,
            quantity=total_qty,
            uom=product.uom,
            warehouse=self.warehouse,
            origin=self.origin or self.name,
            company=self.company,
        )

        # Expand BOM into component lines (programmatic creation, no UI effect)
        await mo.fetch_related("bom")
        await mo.bom.fetch_related("lines")
        await mo._expand_bom_lines()

        if route_step.auto_confirm:
            await mo.action_confirm()
