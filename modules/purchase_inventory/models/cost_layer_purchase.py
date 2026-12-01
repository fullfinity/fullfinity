# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class CostLayerPurchase(Model):
    """A vendor return sends back the units its purchase brought in.

    A return raised from the order (`PurchaseReturn`) ships on its own outbound transfer
    with no transfer to point back at, so base inventory cannot peg it. The purchase line
    on its plan can: the goods going back are the ones that line's receipts brought in, so
    they leave at what those receipts were valued at — which is exactly what GR/IR was
    credited with when they arrived.
    """

    __inherit__ = "CostLayer"

    async def _pegged_layer_ids(cls, transfer_move, product_variant, location):
        # Union, never replacement — another module may peg this issue too.
        ids = set(await super()._pegged_layer_ids(transfer_move, product_variant, location))
        transfer = transfer_move.transfer
        if not transfer or not transfer.is_return or not product_variant or not location:
            return ids

        TransferPlan = get_model("TransferPlan")
        purchase_line_ids = [
            pid
            for pid in await TransferPlan.filter(
                transfer=transfer.id, product_variant=product_variant.id, purchase_line__isnotnull=True
            ).values_list("purchase_line", flat=True).all()
            if pid
        ]
        if not purchase_line_ids:
            return ids
        receipt_ids = [
            tid
            for tid in await TransferPlan.filter(
                purchase_line__in=purchase_line_ids, transfer__is_return=False
            ).values_list("transfer", flat=True).all()
            if tid
        ]
        if not receipt_ids:
            return ids
        ids.update(
            await cls.filter(
                transfer__in=list(set(receipt_ids)),
                product_variant=product_variant.id,
                location=location.id,
                remaining_qty__gt=0,
            ).values_list("id", flat=True).all()
        )
        return ids

    async def _vendor_return_unit_cost(cls, transfer_move, product_variant):
        """What the goods going back were received at: Σ value / Σ quantity of the receipt
        layers of the order line the return names (a box bought at 27.38 is 2.2817 a unit).
        None when the return names no order line, or nothing was received against it."""
        unit = await super()._vendor_return_unit_cost(transfer_move, product_variant)
        if unit is not None:
            return unit
        transfer = transfer_move.transfer
        if not transfer or not transfer.is_return or not product_variant:
            return None
        TransferPlan = get_model("TransferPlan")
        line_ids = [
            pid for pid in await TransferPlan.filter(
                transfer=transfer.id, product_variant=product_variant.id, purchase_line__isnotnull=True
            ).values_list("purchase_line", flat=True).all() if pid
        ]
        if not line_ids:
            return None
        receipt_ids = [
            tid for tid in await TransferPlan.filter(
                purchase_line__in=line_ids, transfer__is_return=False
            ).values_list("transfer", flat=True).all() if tid
        ]
        if not receipt_ids:
            return None
        rows = await cls.filter(
            transfer__in=list(set(receipt_ids)), product_variant=product_variant.id,
            move_type="Receipt", quantity__gt=0,
        ).values_list("quantity", "total_cost").all()
        quantity = sum(float(q or 0.0) for q, _v in rows)
        if quantity <= 0:
            return None
        return round(sum(float(v or 0.0) for _q, v in rows) / quantity, 4)
