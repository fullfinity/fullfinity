# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class CostLayerSales(Model):
    """A customer return re-enters stock at what its sale shipped at.

    The base engine values a return raised from the delivery it reverses. A customer return
    raised from the ORDER instead (`SaleReturn`) arrives on an ordinary inbound receipt with
    no transfer to point back at, so without this it came in at whatever the product cost
    that day — under Standard its standard cost, under FIFO/Average the move's own price —
    and the difference from the cost of sales it unwinds stayed in the accounts with nothing
    behind it. The sale line knows what its goods cost (`delivered_unit_cost`).
    """

    __inherit__ = "CostLayer"

    async def _returned_unit_cost(cls, transfer_move, product_variant):
        unit_cost = await super()._returned_unit_cost(transfer_move, product_variant)
        if unit_cost is not None:
            return unit_cost
        transfer = transfer_move.transfer
        if not transfer or not await transfer.is_customer_return():
            return None
        TransferPlan = get_model("TransferPlan")
        plans = (
            await TransferPlan.filter(transfer=transfer.id, product_variant=product_variant.id)
            .prefetch_related("sale_line")
            .all()
        )
        for plan in plans:
            if plan.sale_line:
                unit_cost = await plan.sale_line.delivered_unit_cost()
                if unit_cost is not None:
                    return unit_cost
        return None
