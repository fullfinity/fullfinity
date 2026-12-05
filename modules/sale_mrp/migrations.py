# SPDX-License-Identifier: Apache-2.0
"""Sale-Manufacturing data migrations — hooks referenced by `data` ledger entries."""
from fullfinity.engine.base import get_model


async def assign_production_to_the_sales_it_serves(env):
    """`data` id=1: a manufacturing order made for a sale order becomes the supply ASSIGNED
    to it.

    Producing such an order used to release the sale order's deliveries by following the
    document links. That release now follows the supply assignment procurement writes, so
    an order still open from before has none — its output would go to whoever is first in
    line. Idempotent: a demand that already has an assignment is left alone.
    """
    ManufacturingOrder = get_model("ManufacturingOrder")
    TransferPlan = get_model("TransferPlan")
    SupplyAssignment = get_model("SupplyAssignment")
    for order in await ManufacturingOrder.filter(
            sale_order__isnotnull=True, state__in=["Draft", "Confirmed", "In Progress"]).all():
        probe = await SupplyAssignment.new({"supply_manufacturing_order": order.id,
                                            "product_variant": order.product_variant_id})
        plans = await TransferPlan.filter(
            TransferPlan.allocation_demand_q(), sale_line__order=order.sale_order_id,
            product_variant=order.product_variant_id,
        ).all()
        await SupplyAssignment.adopt(plans, await probe._incoming_quantity(), supply_manufacturing_order=order.id)
