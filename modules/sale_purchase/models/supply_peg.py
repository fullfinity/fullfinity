# SPDX-License-Identifier: Apache-2.0
"""Serving a made-to-order sale from the goods bought for it.

"To Order" means the units delivered are the ones raised for that order. Nothing enforced
that: the delivery drew on the location's removal order like any other pick, so it shipped
whatever was oldest and — because a cost layer follows the goods — reported that batch's
cost as the order's own. A £10 purchase raised for a customer, shipped against £6 stock
already on the shelf, and the £10 units left in inventory.

The links to do better already existed, in three different modules, and this is the only
place all three are visible at once:

    delivery plan ──sale_line──▶ SaleOrderLine ──order──▶ SaleOrder
                                                              ▲
                                                              │ sale_order
    cost layers ◀──transfer── receipt ──purchase_order──▶ PurchaseOrder

So this bridge — which is where Sales and Purchase meet — answers both halves of the peg:
which batches reservation should take (`Transfer._pegged_supply_lots`) and which layers
costing should draw on (`CostLayer._pegged_layer_ids`).

The granularity is (sale order, variant), because that is the finest link that exists: a
purchase order records the sale order it serves, not the individual line. For a made-to-
order flow that is exact — the purchase was raised for that demand and no other.

Neither half ever REFUSES. A pick whose own goods have been taken by someone else still
ships, valued the ordinary way; the peg is a preference, not a lock. What was actually
consumed stays recorded on the layers, which is a better account than any flag.
"""
from fullfinity.engine.base import *


async def _pegged_receipt_transfer_ids(plan, product_variant):
    """Receipts that delivered the purchases raised for this plan's sale order."""
    if not plan or not product_variant:
        return []

    await plan.fetch_related("sale_line")
    if not plan.sale_line:
        return []
    await plan.sale_line.fetch_related("order")
    order = plan.sale_line.order
    if not order:
        return []

    PurchaseOrder = get_model("PurchaseOrder")
    purchase_ids = await PurchaseOrder.filter(sale_order=order.id).values_list("id", flat=True).all()
    if not purchase_ids:
        return []

    Transfer = get_model("Transfer")
    return list(
        await Transfer.filter(
            purchase_order__in=list(purchase_ids), state="Done"
        ).values_list("id", flat=True).all()
    )


class TransferSupplyPeg(Model):
    """Reservation half: take the batches this order's own purchase brought in."""

    __inherit__ = "Transfer"

    async def _pegged_supply_lots(self, plan):
        # Union, never replacement: manufacturing answers this too (sale_mrp), and an
        # override that returned only its own would silently drop the other's batches.
        lots = list(await super()._pegged_supply_lots(plan))
        await plan.fetch_related("product_variant")
        receipt_ids = await _pegged_receipt_transfer_ids(plan, plan.product_variant)
        if not receipt_ids:
            return lots

        TransferLine = get_model("TransferLine")
        lines = (
            await TransferLine.filter(
                transfer__in=receipt_ids,
                product_variant=plan.product_variant.id,
                lot__isnotnull=True,
            )
            .prefetch_related("lot")
            .order_by("id ASC")
            .all()
        )
        # Deduplicated, receipt order preserved: reservation is handed each in turn and
        # takes what it can, so a lot since shipped simply yields nothing.
        seen = {lot.id for lot in lots}
        for line in lines:
            if line.lot and line.lot.id not in seen:
                seen.add(line.lot.id)
                lots.append(line.lot)
        return lots


class CostLayerSupplyPeg(Model):
    """Costing half: draw on the layers this order's own purchase created.

    The half no lot can reach. An untracked product has no lot to get wrong, so the wrong
    COST was the entire fault and nothing on screen showed it.
    """

    __inherit__ = "CostLayer"

    async def _pegged_layer_ids(cls, transfer_move, product_variant, location):
        # Union with whatever another supply module already pegged — see the note on
        # `_pegged_supply_lots`.
        ids = set(await super()._pegged_layer_ids(transfer_move, product_variant, location))
        if not transfer_move.transfer_id or not product_variant or not location:
            return ids

        TransferPlan = get_model("TransferPlan")
        # Per variant — the granularity costing works at. A transfer carrying several
        # products has a plan each, and only this move's own is being valued.
        plans = await TransferPlan.filter(
            transfer=transfer_move.transfer_id, product_variant=product_variant.id
        ).all()

        receipt_ids = set()
        for plan in plans:
            receipt_ids.update(await _pegged_receipt_transfer_ids(plan, product_variant))
        if not receipt_ids:
            return ids

        CostLayer = get_model("CostLayer")
        # Only what is still on hand HERE: a layer already consumed, or in another location,
        # is not something this issue can draw on.
        ids.update(
            await CostLayer.filter(
                transfer__in=list(receipt_ids),
                product_variant=product_variant.id,
                location=location.id,
                remaining_qty__gt=0,
            ).values_list("id", flat=True).all()
        )
        return ids
