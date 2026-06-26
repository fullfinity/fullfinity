from datetime import date, timedelta

from fullfinity.engine.base import *
from fullfinity.engine.middleware import get_param

from ._capacity import available_minutes

# How far ahead the rough-cut check sums available capacity.
_ROUGH_CUT_WINDOW_DAYS = 30


class PlanningRunMrpCapacity(Model):
    """Rough-cut capacity check on the planning confirm seam.

    Overrides the base ``before_confirm`` no-op to warn — never block — when the
    manufactured orders about to be confirmed would push a work center past its
    available capacity over the lookahead window. Inert unless the feature gate is
    on, and additive: a non-manufacturing plan, or one with no BOM operations,
    produces no warnings, so the confirm behaves exactly as before."""

    __inherit__ = "PlanningRun"

    async def before_confirm(self, lines):
        warnings = list(await super().before_confirm(lines))

        if (await get_param("mrp_use_capacity_planning")) != "true":
            return warnings

        # Aggregate the operation minutes the manufactured lines would add, per work center.
        Bom = get_model("Bom")
        added_minutes = {}   # work_center_id -> minutes
        wc_names = {}
        for line in lines or []:
            if line.suggested_action != "Manufacture":
                continue
            qty = line.suggested_qty or 0
            if qty <= 0:
                continue
            await line.fetch_related("product_variant", "product_variant__product")
            variant = line.product_variant
            product = variant.product if variant else None
            if not product:
                continue
            bom = await Bom.find_bom(product=product, product_variant=variant, type="Normal")
            if not bom:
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
                minutes = (op.setup_time or 0) + (op.duration_per_unit or 0) * ratio + (op.cleanup_time or 0)
                if efficiency:
                    minutes = minutes / efficiency
                added_minutes[wc.id] = added_minutes.get(wc.id, 0) + minutes
                wc_names[wc.id] = wc.name

        if not added_minutes:
            return warnings

        # Compare against the remaining capacity over the lookahead window.
        WorkCenter = get_model("WorkCenter")
        today = date.today()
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
                    f"Work center '{wc_names[wc_id]}' would be overloaded: needs "
                    f"{round(minutes)} min but only {round(remaining)} min are available over "
                    f"the next {_ROUGH_CUT_WINDOW_DAYS} days (over by {round(over)} min)."
                )

        return warnings
