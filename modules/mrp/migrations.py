# SPDX-License-Identifier: Apache-2.0
"""Manufacturing data migrations — hooks referenced by `data` ledger entries."""


async def make_worksheet_documents_private(env):
    """`data` id=9: worksheet documents (engineering drawings, spec sheets) on routing
    operations and work orders were stored as PUBLIC attachments, and the filestore route
    serves a public attachment to anyone who names its sequential id. New ones are stored
    private; this makes the ones already written private too.

    Nothing that should keep working depends on them being public: the backend forms read
    them with the user's own session, and the Shop Floor kiosk hands the operator a signed
    URL. Idempotent, and a no-op on a fresh database.
    """
    await env.conn.execute(
        """
        UPDATE attachment
           SET is_public = false
         WHERE is_public
           AND model IN ('WorkOrder', 'BomOperation')
           AND field = 'worksheet_document'
        """
    )


async def _stock_leg_plans(plans):
    """Each plan as the demand that takes from stock (a multi-step flow's first leg)."""
    mapped = []
    for plan in plans:
        await plan.fetch_related("transfer")
        mapped.append(await plan.transfer._stock_leg_plan(plan))
    return mapped


async def assign_sub_assemblies_to_their_parents(env):
    """`data` id=11: a sub-assembly made for a parent order becomes the supply ASSIGNED to
    the parent's component demand.

    Producing a sub-assembly used to release its parent's component pick by following the
    parent link. That release now follows the supply assignment procurement writes, so a
    sub-assembly still open from before has none — its output would go to whoever is first
    in line. Idempotent: a demand that already has an assignment is left alone.
    """
    from fullfinity.engine.base import get_model

    ManufacturingOrder = get_model("ManufacturingOrder")
    TransferPlan = get_model("TransferPlan")
    SupplyAssignment = get_model("SupplyAssignment")
    for order in await ManufacturingOrder.filter(
            parent_manufacturing_order__isnotnull=True, state__in=["Draft", "Confirmed", "In Progress"]).all():
        probe = await SupplyAssignment.new({"supply_manufacturing_order": order.id,
                                            "product_variant": order.product_variant_id})
        plans = await _stock_leg_plans(await TransferPlan.filter(
            manufacturing_order=order.parent_manufacturing_order_id, product_variant=order.product_variant_id,
            transfer__state__in=["Waiting", "Ready"]).all())
        await SupplyAssignment.adopt(plans, await probe._incoming_quantity(), supply_manufacturing_order=order.id)
