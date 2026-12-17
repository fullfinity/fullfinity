# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ReplenishmentNeedPurchase(Model):
    """Purchasing on the Replenishment screen: purchase orders not yet confirmed as supply on
    its way, and for a product that is bought, its vendor and the vendor's lead time.

    A confirmed order has a receipt, which the base projection already counts; before that
    the order is the only record of the supply. Leaving it out is what made the daily job
    order the same shortfall again on every run while the first request for quotation waited
    for a buyer — each run adding its quantity onto that same draft line.
    """

    __inherit__ = "ReplenishmentNeed"

    vendor = ManyToOne(
        "Contact",
        related_name="replenishment_needs",
        description="Vendor",
        on_delete="SET NULL",
        readonly=True,
        hint="Who Buy orders from: the product's preferred vendor.",
    )
    _selection_add = {"lead_time_basis": ["Vendor"]}

    # The states in which a purchase order has no receipt yet.
    _UNRECEIVED_PO_STATES = ("RFQ", "Sent")

    async def _more_events(cls, keys):
        """A request for quotation is stock on its way to its warehouse's stock location —
        where bought goods end up however many steps the receipt takes — due on the order's
        expected date."""
        events = await super()._more_events(keys)
        variant_ids = sorted({vid for vid, _ in keys})
        if not variant_ids:
            return events
        stock = "order__operation_type__warehouse__location_stock__id"
        lines = await (
            get_model("PurchaseOrderLine")
            .filter(
                product_variant__in=variant_ids,
                display_type="Product",
                order__state__in=list(cls._UNRECEIVED_PO_STATES),
                order__operation_type__warehouse__location_stock__isnull=False,
            )
            .order_by()
            .values(
                "product_variant__id", stock, "uom__id", "quantity", "order__id", "order__name",
                "order__expected_date", "order__date", "order__vendor__id",
            )
            .all()
        )
        for line in lines:
            key = (line["product_variant__id"], line[stock])
            if key not in keys or not line.get("quantity"):
                continue
            events.append(
                (key, line.get("uom__id"), line.get("order__expected_date") or line.get("order__date"),
                 line["quantity"], line.get("order__name") or "", line.get("order__vendor__id"),
                 {"purchase_order": line["order__id"]})
            )
        return events

    async def _supply_details(cls, entries):
        """For Buy: the vendor it orders from, and — with no rule to say — that vendor's
        lead time. One lookup for every row."""
        await super()._supply_details(entries)
        bought = [e for e in entries if e["method"] == "Buy" and e["product"]]
        if not bought:
            return
        best = await get_model("ProductVendor").best_entries(
            [{"product": e["product"], "quantity": 1.0, "product_variant": e["variant"]} for e in bought]
        )
        for entry, vendor_entry in zip(bought, best):
            entry["extra"]["vendor"] = vendor_entry.vendor_id if vendor_entry else None
            if not entry["rule"] and vendor_entry:
                entry["lead_days"] = vendor_entry.lead_time
                entry["lead_time_basis"] = "Vendor"


class ReplenishmentNeedLinePurchase(Model):
    __inherit__ = "ReplenishmentNeedLine"

    purchase_order = ManyToOne(
        "PurchaseOrder",
        related_name="replenishment_need_lines",
        description="Purchase Order",
        on_delete="CASCADE",
    )

    async def action_open_document(self):
        if self.purchase_order_id:
            return await get_action(model="PurchaseOrder", record_id=self.purchase_order_id)
        return await super().action_open_document()
