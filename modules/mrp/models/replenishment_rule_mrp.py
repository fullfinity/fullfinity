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

    async def _replenish(self):
        """Manufacture straight from the rule's bill of materials; every other method is
        the base's. A missing bill raises its UserError like any other unrunnable rule —
        the button shows it, the scheduled job keeps it on the rule."""
        if self.replenish_method != "Manufacture":
            return await super()._replenish()
        await self.compute_suggested_qty()
        if self.suggested_qty <= 0:
            return None
        return await self._create_manufacturing_order()

    # Orders still to produce. A finished order's output is on hand already; a cancelled
    # one will never come.
    _OPEN_MO_STATES = ("Draft", "Confirmed", "In Progress")

    async def _pending_supply_elsewhere(self):
        """An open manufacturing order is stock on its way to its finished-goods location.

        Only orders that deliver there directly: one whose output travels on through a
        finished-goods transfer is already counted by that transfer.
        """
        pending = await super()._pending_supply_elsewhere()
        variant_ids = sorted({rule.product_variant_id for rule in self if rule.product_variant_id})
        if not variant_ids:
            return pending
        rows = (
            await get_model("ManufacturingOrder")
            .filter(
                product_variant__in=variant_ids,
                state__in=list(self._OPEN_MO_STATES),
                finished_transfer__isnull=True,
                dest_location__isnull=False,
            )
            .order_by()
            .annotate(qty=Sum("quantity"), produced=Sum("qty_produced"))
            .group_by("product_variant__id", "dest_location__id", "uom__id")
            .all()
        )
        for row in rows:
            key = (row["product_variant__id"], row["dest_location__id"], row.get("uom__id"))
            remaining = (row.get("qty") or 0.0) - (row.get("produced") or 0.0)
            if remaining > 0:
                pending[key] = pending.get(key, 0.0) + remaining
        return pending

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
