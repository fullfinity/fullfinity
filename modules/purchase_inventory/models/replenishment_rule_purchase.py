# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ReplenishmentRulePurchase(Model):
    """A purchase order not yet confirmed is stock on its way, for the reorder rule.

    A confirmed order has a receipt, which the base forecast already counts; before that the
    order is the only record of the supply. Leaving it out is what made the daily job order
    the same shortfall again on every run while the first RFQ waited for a buyer — each run
    adding its quantity onto that same draft line.
    """

    __inherit__ = "ReplenishmentRule"

    # The states in which a purchase order has no receipt yet.
    _UNRECEIVED_PO_STATES = ("RFQ", "Sent")

    async def _pending_supply_elsewhere(self):
        pending = await super()._pending_supply_elsewhere()
        variant_ids = sorted({rule.product_variant_id for rule in self if rule.product_variant_id})
        if not variant_ids:
            return pending
        # Goods bought for a warehouse end up in its stock location, however many steps the
        # receipt takes to get them there — so that is the location an RFQ supplies.
        warehouse_stock = "order__operation_type__warehouse__location_stock__id"
        rows = (
            await get_model("PurchaseOrderLine")
            .filter(
                product_variant__in=variant_ids,
                display_type="Product",
                order__state__in=list(self._UNRECEIVED_PO_STATES),
                order__operation_type__warehouse__location_stock__isnull=False,
            )
            .order_by()
            .annotate(qty=Sum("quantity"))
            .group_by("product_variant__id", warehouse_stock, "uom__id")
            .all()
        )
        for row in rows:
            key = (row["product_variant__id"], row[warehouse_stock], row.get("uom__id"))
            pending[key] = pending.get(key, 0.0) + (row.get("qty") or 0.0)
        return pending
