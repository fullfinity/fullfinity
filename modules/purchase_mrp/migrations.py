# SPDX-License-Identifier: Apache-2.0
"""Purchase-Manufacturing data migrations — hooks referenced by `data` ledger entries."""
from fullfinity.engine.base import get_model


async def assign_purchases_to_the_production_they_serve(env):
    """`data` id=1: a component bought for a manufacturing order becomes the supply ASSIGNED
    to that order's component demand.

    Receiving it used to release the order's component pick by following the purchase's
    link to the order. That release now follows the supply assignment procurement writes,
    so a purchase still open from before has none — its goods would go to whoever is first
    in line. Idempotent: a demand that already has an assignment is left alone.
    """
    PurchaseOrder = get_model("PurchaseOrder")
    TransferPlan = get_model("TransferPlan")
    SupplyAssignment = get_model("SupplyAssignment")
    orders = await PurchaseOrder.filter(
        manufacturing_order__isnotnull=True, state__in=["RFQ", "Sent", "Purchase Order"],
    ).prefetch_related("lines").all()
    for order in orders:
        for line in order.lines or []:
            if line.display_type != "Product" or not line.product_variant_id:
                continue
            probe = await SupplyAssignment.new({"supply_purchase_line": line.id,
                                                "product_variant": line.product_variant_id})
            plans = []
            for plan in await TransferPlan.filter(
                    manufacturing_order=order.manufacturing_order_id, product_variant=line.product_variant_id,
                    transfer__state__in=["Waiting", "Ready"]).all():
                await plan.fetch_related("transfer")
                plans.append(await plan.transfer._stock_leg_plan(plan))
            await SupplyAssignment.adopt(plans, await probe._incoming_quantity(), supply_purchase_line=line.id)
