# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class RentalSwapWizardInventory(Model):
    """A swap of a unit with a serial or lot number names both units: the one coming back
    (one this rental has out) and its replacement (one on the shelf)."""

    __inherit__ = "RentalSwapWizard"

    is_tracked = Boolean(default=False, description="Tracked Units")
    lot_returned = ManyToOne(
        "Lot",
        related_name="rental_swaps_returned",
        description="Unit Coming Back",
        on_delete="SET NULL",
        filter="Q(product__variants=product_variant)",
        hint="The serial or lot number of the unit the customer hands back.",
    )
    lot_replacement = ManyToOne(
        "Lot",
        related_name="rental_swaps_replacement",
        description="Replacement",
        on_delete="SET NULL",
        filter="Q(product__variants=product_variant)",
        hint="The serial or lot number of the unit going out in its place.",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context or {})
        line = defaults.get("rental_line")
        defaults["is_tracked"] = False
        defaults["lot_returned"] = None
        defaults["lot_replacement"] = None
        if not line:
            return defaults
        await line.fetch_related("order", "product_variant", "product_variant__product")
        product = line.product_variant.product if line.product_variant else None
        order = await get_model("RentalOrder").filter(id=line.order_id).first()
        if not product or product.tracking == "None" or not await order._rental_stock_locations():
            return defaults
        defaults["is_tracked"] = True
        out = await get_model("RentalOrderLine").units_out(line_ids=[line.id])
        if len(out) == 1:
            # One unit out: it is the one coming back.
            ((_line_id, lot_id),) = out
            defaults["lot_returned"] = await get_model("Lot").filter(id=lot_id).first()
        return defaults

    async def _record_swap(self, order, line):
        if not self.is_tracked:
            return await super()._record_swap(order, line)
        swap = {
            "returned": self.lot_returned.id if self.lot_returned else None,
            "replacement": self.lot_replacement.id if self.lot_replacement else None,
        }
        return await super()._record_swap(order.with_ctx(rental_swap=swap), line)
