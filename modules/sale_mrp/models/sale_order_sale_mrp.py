from fullfinity.engine.base import *
from fullfinity.engine.core.models.action_builder import get_action


class SaleOrderSaleMrp(Model):
    """Surface related Manufacturing Orders on the Sale Order.

    MOs created via the On-Order route inherit the SO name into their `origin`
    field (through the Transfer chain in mrp's `_procure_manufacture`). Since
    SaleOrder.name is immutable once assigned, matching on origin is reliable
    and needs no extra FK or backfill.
    """

    __inherit__ = "SaleOrder"

    mo_count = Integer(
        description="Manufacturing Orders Count",
        calculate="compute_mo_count",
        store=False,
    )

    @Model.calculate()
    async def compute_mo_count(self):
        if not self.name:
            self.mo_count = 0
            return

        ManufacturingOrder = get_model("ManufacturingOrder")
        self.mo_count = await ManufacturingOrder.filter(origin=self.name).count()

    async def action_view_manufacturing_orders(self):
        if not self.name:
            return

        ManufacturingOrder = get_model("ManufacturingOrder")
        mos = await ManufacturingOrder.filter(origin=self.name).all()
        mo_ids = [m.id for m in mos]

        if not mo_ids:
            return

        return await get_action(
            model="ManufacturingOrder",
            global_filter=f"Q(id__in={mo_ids})",
        )
