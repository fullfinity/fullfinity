# SPDX-License-Identifier: Apache-2.0
"""Serving a made-to-order sale from the goods MADE for it.

The manufacturing twin of sale_purchase's peg, and it exists for the same reason: "To
Order" means the units delivered are the ones raised for that order, and a cost layer
follows the goods — so a delivery that ships older stock reports that batch's cost as the
order's margin. Buying and making are the two ways supply gets raised; both have to answer,
or a made-to-order product that is manufactured stays wrong while a bought one is right.

The links already exist: the MO records the sale order whose demand triggered it
(`ManufacturingOrder.sale_order`), and the transfer that brought its output into stock
(`finished_transfer`), whose moves created the layers.

Both hooks UNION with what came before rather than replacing it — a product can be part
bought and part made, and an override that answered only for itself would quietly discard
the other's.
"""
from fullfinity.engine.base import *


async def _pegged_production_transfer_ids(plan):
    """Finished-goods transfers of the orders made for this plan's sale order."""
    if not plan:
        return []

    await plan.fetch_related("sale_line")
    if not plan.sale_line:
        return []
    await plan.sale_line.fetch_related("order")
    order = plan.sale_line.order
    if not order:
        return []

    ManufacturingOrder = get_model("ManufacturingOrder")
    orders = await ManufacturingOrder.filter(sale_order=order.id).all()
    return [mo.finished_transfer_id for mo in orders if mo.finished_transfer_id]


class TransferSupplyPegMrp(Model):
    """Reservation half: take the batches this order's own production made."""

    __inherit__ = "Transfer"

    async def _pegged_supply_lots(self, plan):
        lots = list(await super()._pegged_supply_lots(plan))
        await plan.fetch_related("product_variant")
        transfer_ids = await _pegged_production_transfer_ids(plan)
        if not transfer_ids or not plan.product_variant:
            return lots

        TransferLine = get_model("TransferLine")
        lines = (
            await TransferLine.filter(
                transfer__in=transfer_ids,
                product_variant=plan.product_variant.id,
                lot__isnotnull=True,
            )
            .prefetch_related("lot")
            .order_by("id ASC")
            .all()
        )
        seen = {lot.id for lot in lots}
        for line in lines:
            if line.lot and line.lot.id not in seen:
                seen.add(line.lot.id)
                lots.append(line.lot)
        return lots


class CostLayerSupplyPegMrp(Model):
    """Costing half: draw on the layers this order's own production created."""

    __inherit__ = "CostLayer"

    async def _pegged_layer_ids(cls, transfer_move, product_variant, location):
        ids = set(await super()._pegged_layer_ids(transfer_move, product_variant, location))
        if not transfer_move.transfer_id or not product_variant or not location:
            return ids

        TransferPlan = get_model("TransferPlan")
        plans = await TransferPlan.filter(
            transfer=transfer_move.transfer_id, product_variant=product_variant.id
        ).all()

        transfer_ids = set()
        for plan in plans:
            transfer_ids.update(await _pegged_production_transfer_ids(plan))
        if not transfer_ids:
            return ids

        CostLayer = get_model("CostLayer")
        ids.update(
            await CostLayer.filter(
                transfer__in=list(transfer_ids),
                product_variant=product_variant.id,
                location=location.id,
                remaining_qty__gt=0,
            ).values_list("id", flat=True).all()
        )
        return ids
