# SPDX-License-Identifier: Apache-2.0
from datetime import datetime

from fullfinity.engine.base import *


class SaleOrderLineSaleMrp(Model):
    """Fold Manufacturing Orders into a sale line's stock-availability ETA.

    A confirmed-but-unproduced MO is future incoming stock, but its finished
    goods land as a produce-time move (Production -> Stock), not a pending
    receipt transfer — so sale_inventory's transfer-based resolver can't see it.
    Here we extend that resolver (via super()) to also consider open MOs
    producing the variant into the order's warehouse, keyed off `scheduled_end`.
    """

    __inherit__ = "SaleOrderLine"

    # Manufacturing is the other way a demand-driven line gets supplied, so it offers the
    # demand-driven modes for the same reason sale_purchase does: the Manufacture route
    # turns the line's shortfall into a production order. Base sale_inventory declares only
    # "To Stock" (see SaleOrderLineInventory.procurement). Both bridges may contribute the
    # same two values — a product can be both bought and made, and Product.procurement_trigger
    # is already contributed twice over the same way.
    _selection_add = {"procurement": ["On Demand", "To Order"]}
    # Same reasoning as the purchase bridge: blank means "follow the product's Procurement",
    # which is exactly what a line reverts to when nothing can supply it on demand any more.
    _selection_ondelete = {"procurement": {"On Demand": "clear", "To Order": "clear"}}

    async def _stock_supply_dates(self, variant_ids, warehouse):
        result = await super()._stock_supply_dates(variant_ids, warehouse)

        ManufacturingOrder = get_model("ManufacturingOrder")
        open_states = ["Draft", "Confirmed", "In Progress"]
        # Two stored columns, and the variant read as an FK id. Loading these orders with
        # their computed fields would derive each one's `availability` — which walks its
        # component legs and their transfer plans — just to read a date off the header.
        orders = await (
            ManufacturingOrder.filter(
                product_variant__in=list(variant_ids),
                state__in=open_states,
                warehouse=warehouse,
            )
            .skip_calculated_fields()
            .with_fields("product_variant", "scheduled_end")
            .all()
        )

        for mo in orders:
            when = mo.scheduled_end
            if not when:
                continue
            when = when.date() if isinstance(when, datetime) else when
            vid = mo.product_variant_id
            if vid and (vid not in result or when < result[vid]):
                result[vid] = when
        return result
