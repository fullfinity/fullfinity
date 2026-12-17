# SPDX-License-Identifier: Apache-2.0
from datetime import datetime

from fullfinity.engine.base import *


class ReplenishmentNeedMrp(Model):
    """Manufacturing on the Replenishment screen: open manufacturing orders as supply on its
    way, and for a product that is made, its bill of materials and manufacturing lead time."""

    __inherit__ = "ReplenishmentNeed"

    bom = ManyToOne(
        "Bom",
        related_name="replenishment_needs",
        description="Bill of Materials",
        on_delete="SET NULL",
        readonly=True,
        hint="The bill of materials Manufacture builds from.",
    )
    _selection_add = {"lead_time_basis": ["Manufacturing"]}

    # Orders still to produce. A finished order's output is on hand already; a cancelled
    # one will never come.
    _OPEN_MO_STATES = ("Draft", "Confirmed", "In Progress")

    async def _more_events(cls, keys):
        """An open manufacturing order is stock on its way to its finished-goods location,
        due when it is scheduled to finish. Only orders that deliver there directly: one
        whose output travels on through a finished-goods transfer is counted by that
        transfer."""
        events = await super()._more_events(keys)
        variant_ids = sorted({vid for vid, _ in keys})
        location_ids = sorted({lid for _, lid in keys})
        if not variant_ids:
            return events
        orders = await (
            get_model("ManufacturingOrder")
            .filter(
                product_variant__in=variant_ids,
                state__in=list(cls._OPEN_MO_STATES),
                finished_transfer__isnull=True,
                dest_location__in=location_ids,
            )
            .order_by()
            .values(
                "id", "name", "product_variant__id", "dest_location__id", "uom__id",
                "quantity", "qty_produced", "scheduled_end", "date_deadline", "scheduled_start",
            )
            .all()
        )
        for order in orders:
            key = (order["product_variant__id"], order["dest_location__id"])
            remaining = (order.get("quantity") or 0.0) - (order.get("qty_produced") or 0.0)
            if key not in keys or remaining <= 0:
                continue
            when = order.get("scheduled_end") or order.get("date_deadline") or order.get("scheduled_start")
            day = when.date() if isinstance(when, datetime) else when
            events.append(
                (key, order.get("uom__id"), day, remaining, order.get("name") or "", None,
                 {"manufacturing_order": order["id"]})
            )
        return events

    async def _supply_details(cls, entries):
        """For Manufacture: the bill of materials it builds from, and — with no rule to say
        — the product's manufacturing lead time."""
        await super()._supply_details(entries)
        Bom = get_model("Bom")
        made = [e for e in entries if e["method"] == "Manufacture"]
        if not made:
            return
        for entry in made:
            rule = entry["rule"]
            bom_id = rule.manufacturing_bom_id if rule else None
            if not bom_id:
                bom = await Bom.find_production_bom(product=entry["product"], product_variant=entry["variant"])
                bom_id = bom.id if bom else None
            entry["extra"]["bom"] = bom_id
            if not rule:
                await entry["variant"].compute_effective_manufacturing_lead_time()
                entry["lead_days"] = entry["variant"].effective_manufacturing_lead_time
                entry["lead_time_basis"] = "Manufacturing"

    async def _rule_spec_extra(self):
        extra = await super()._rule_spec_extra()
        if self.bom_id:
            extra["manufacturing_bom"] = self.bom_id
        return extra


class ReplenishmentNeedLineMrp(Model):
    __inherit__ = "ReplenishmentNeedLine"

    manufacturing_order = ManyToOne(
        "ManufacturingOrder",
        related_name="replenishment_need_lines",
        description="Manufacturing Order",
        on_delete="CASCADE",
    )

    async def action_open_document(self):
        if self.manufacturing_order_id:
            return await get_action(model="ManufacturingOrder", record_id=self.manufacturing_order_id)
        return await super().action_open_document()
