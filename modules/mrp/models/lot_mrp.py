# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import name_search_ctx


class LotMrp(Model):
    """mrp layer on Lot: manufacturing joins one lot to others.

    Base inventory traces a lot through its own moves only — a lot keeps its identity
    from receipt to delivery. Manufacturing is where lots meet: an order consumes
    component lots and produces finished ones. Answering `_trace_links` with those is
    all the lot trace tree (`LotTraceReport`) and the recall (`Lot.action_recall`) need to
    follow a component into what was built from it, and a finished serial back to what
    went into it.
    """

    __inherit__ = "Lot"

    async def _trace_links(self, direction):
        links = await super()._trace_links(direction)
        MO = get_model("ManufacturingOrder")
        if direction == "Backward":
            mo = await MO.producing_order(self)
            orders = [mo] if mo else []
        else:
            orders = await MO.consuming_orders(self)
        for mo in orders:
            lots = await (mo.consumed_lots() if direction == "Backward" else mo.produced_lots())
            links.append({
                "name": mo.name,
                "kind": "Manufactured" if direction == "Backward" else "Consumed",
                "date": None,
                "reference": mo.origin or "",
                "lots": [(lot, qty, uom) for lot, qty, _variant, uom in lots],
            })
        return links

    async def name_search(cls, term=None, limit=None, filters=None, operator="icontains"):
        # A lot picker that names a manufacturing order (`ctx: {produced_by_order:
        # "[manufacturing_order]"}`, the unbuild form) offers only the lots and serials that
        # order produced — taking an order apart means taking apart what IT built. Every other
        # Lot picker sends no such ctx and is unaffected.
        order_id = name_search_ctx.get().get("produced_by_order")
        if isinstance(order_id, dict):
            order_id = order_id.get("id")
        if order_id:
            order = await get_model("ManufacturingOrder").filter(id=order_id).first()
            scope = Q(id__in=sorted(await order.produced_lot_ids() if order else set()))
            filters = (filters & scope) if filters is not None else scope
        return await super().name_search(term=term, limit=limit, filters=filters, operator=operator)
