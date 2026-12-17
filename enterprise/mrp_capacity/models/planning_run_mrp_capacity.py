# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from datetime import timedelta

from fullfinity.engine.base import *

from ._capacity import available_minutes

# How far ahead the rough-cut check sums available capacity.
_ROUGH_CUT_WINDOW_DAYS = 30


class PlanningRunMrpCapacity(Model):
    """Rough-cut capacity check on the planning confirm seam.

    Overrides the base ``before_confirm`` no-op to warn — never block — when the
    manufactured orders about to be confirmed would push a work center past its
    available capacity over the lookahead window. Additive: a non-manufacturing
    plan, or one with no BOM operations, produces no warnings, so the confirm
    behaves exactly as before when this module isn't installed."""

    __inherit__ = "PlanningRun"

    async def before_confirm(self, lines):
        warnings = list(await super().before_confirm(lines))

        # Aggregate the operation minutes the manufactured lines would add, per work center.
        Bom = get_model("Bom")
        added_minutes = {}   # work_center_id -> minutes
        wc_names = {}
        for line in lines or []:
            if line.suggested_action != "Manufacture":
                continue
            qty = line.suggested_qty
            if qty <= 0:
                continue
            await line.fetch_related("product_variant", "product_variant__product")
            variant = line.product_variant
            product = variant.product if variant else None
            if not product:
                continue
            # Normal only, deliberately — not `find_production_bom`. This measures load on
            # OUR work centers, and a subcontracted order runs none of its operations here
            # (confirm creates no work orders for it), so folding its BoM in would book
            # capacity against a vendor's labour.
            bom = await Bom.find_bom(product=product, product_variant=variant)
            if not bom:
                continue
            # Skip subcontracted bills: this measures load on OUR work centers, and a
            # vendor-built order runs none of its operations here (confirm creates no work
            # orders for it), so folding it in would book capacity against a vendor's labour.
            if bom.subcontractor_id:
                continue
            await bom.fetch_related("operations")
            bom_qty = bom.quantity or 1.0
            ratio = qty / bom_qty
            for op in bom.operations or []:
                await op.fetch_related("work_center")
                wc = op.work_center
                if not wc:
                    continue
                efficiency = (wc.time_efficiency or 100.0) / 100.0
                minutes = op.setup_time + op.duration_per_unit * ratio + op.cleanup_time
                if efficiency:
                    minutes = minutes / efficiency
                added_minutes[wc.id] = added_minutes.get(wc.id, 0) + minutes
                wc_names[wc.id] = wc.name

        if not added_minutes:
            return warnings

        # Compare against the remaining capacity over the lookahead window.
        WorkCenter = get_model("WorkCenter")
        today = await company_today(self.company_id)
        for wc_id, minutes in added_minutes.items():
            wc = await WorkCenter.filter(id=wc_id).first()
            if not wc:
                continue
            remaining = 0
            for offset in range(_ROUGH_CUT_WINDOW_DAYS):
                remaining += await available_minutes(wc, today + timedelta(days=offset))
            if minutes > remaining:
                over = minutes - remaining
                warnings.append(
                    t_plural(
                        "Work center '{work_center}' would be overloaded: needs {needed} min but "
                        "only {available} min are available over the next {count} day "
                        "(over by {over} min).",
                        "Work center '{work_center}' would be overloaded: needs {needed} min but "
                        "only {available} min are available over the next {count} days "
                        "(over by {over} min).",
                        count=_ROUGH_CUT_WINDOW_DAYS,
                        work_center=wc_names[wc_id],
                        needed=round(minutes),
                        available=round(remaining),
                        over=round(over),
                    )
                )

        return warnings
