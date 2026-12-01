# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class SplitOrderWizard(Model):
    """The Split panel on a manufacturing order: how much to move to a new order.

    Opened by the order's Split button (`ManufacturingOrder.action_split`). The planner
    says how much to split off; the order keeps the rest. Defaults to half, rounded down
    to the order's unit, which is the common case — but it is a default, not the rule.
    """

    _transient = True
    _verbose_name = "Split"

    manufacturing_order = ManyToOne(
        "ManufacturingOrder",
        related_name="split_wizards",
        required=True,
        description="Manufacturing Order",
        on_delete="CASCADE",
    )
    uom = ManyToOne(
        "UoM",
        related_name="split_order_wizards",
        description="Unit of Measure",
        on_delete="SET NULL",
        readonly=True,
    )
    quantity = Float(
        description="To Produce",
        readonly=True,
        suffix_field="uom",
        precision="uom__rounding",
    )
    split_qty = Float(
        default=0.0,
        required=True,
        description="Split Off",
        hint="Moves to a new draft order. This order keeps the rest, with its components "
        "and work orders scaled down to match.",
        suffix_field="uom",
        precision="uom__rounding",
    )
    keep_qty = Float(
        description="Stays on This Order",
        readonly=True,
        suffix_field="uom",
        precision="uom__rounding",
    )

    @Model.ui_effect("split_qty")
    async def on_split_qty_change(self):
        self.keep_qty = max(0.0, self.quantity - self.split_qty)

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context)
        mo_id = (context or {}).get("active_id") or (context or {}).get("default_manufacturing_order")
        if not mo_id:
            return defaults
        mo = await get_model("ManufacturingOrder").filter(id=mo_id).prefetch_related("uom").first()
        if not mo:
            return defaults
        defaults["manufacturing_order"] = mo
        if mo.uom:
            defaults["uom"] = mo.uom
        defaults["quantity"] = mo.quantity
        half = mo.quantity / 2
        step = mo.uom.rounding if mo.uom and mo.uom.rounding else 0
        if step:
            # Down to a whole step of the unit: half of 5 Units is 2, not 2.5.
            half = int(half / step + 1e-9) * step
        defaults["split_qty"] = half
        defaults["keep_qty"] = mo.quantity - half
        return defaults

    async def action_split(self):
        await self.fetch_related("manufacturing_order")
        return await self.manufacturing_order.split_off(self.split_qty)
