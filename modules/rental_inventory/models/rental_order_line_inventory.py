# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class RentalOrderLineInventory(Model):
    """Which serial- or lot-numbered units a rental line has out, read from the documents
    that moved them.

    There is no second record of it: a done pickup transfer's lines add the lots they sent
    out, a done return transfer's lines take back the ones that came home, and a done scrap
    order takes off a unit written off as lost — all linked to the rental line. So a unit
    returned or lost drops out on its own, and a serial can never be returned twice.
    """

    __inherit__ = "RentalOrderLine"

    units_out_summary = Char(
        max_length=255,
        calculate="compute_units_out_summary",
        store=False,
        description="Units Out",
        hint="The serial or lot numbers of this line still with the customer.",
    )

    async def units_out(cls, line_ids=None, lot_ids=None):
        """``{(rental line id, lot id): quantity}`` of tracked units out on rent, in the
        product's unit — for the given lines and/or lots, or all of them."""
        TransferLine = get_model("TransferLine")
        ScrapOrder = get_model("ScrapOrder")
        scope = Q(rental_line__isnull=False) & Q(lot__isnull=False)
        if line_ids is not None:
            if not line_ids:
                return {}
            scope &= Q(rental_line__in=list(line_ids))
        if lot_ids is not None:
            if not lot_ids:
                return {}
            scope &= Q(lot__in=list(lot_ids))
        balances = {}
        # A trusted read of the warehouse's documents on behalf of the rental, whose users
        # need not be able to open a transfer to know which units their customer holds.
        with elevate():
            for event, sign in (("Pickup", 1.0), ("Return", -1.0)):
                moved = await TransferLine.filter(
                    scope & Q(transfer__state="Done") & Q(transfer__rental_event=event) & Q(done_qty__gt=0)
                ).all()
                for line in moved:
                    key = (line.rental_line_id, line.lot_id)
                    balances[key] = balances.get(key, 0.0) + sign * await line.get_qty_in_product_uom(line.done_qty)
            for scrap in await ScrapOrder.filter(scope & Q(state="Done")).all():
                key = (scrap.rental_line_id, scrap.lot_id)
                balances[key] = balances.get(key, 0.0) - await scrap.get_qty_in_product_uom()
        return {key: round(qty, 6) for key, qty in balances.items() if qty > 1e-9}

    async def returned_unit_conditions(self):
        """``[(Lot, quantity, condition)]`` for every unit of this line that has come back
        or been written off, read from the documents that moved it: a return transfer's
        line carries the condition the unit came back in, a scrap order is a unit Lost."""
        with elevate():
            moved = await get_model("TransferLine").filter(
                rental_line=self.id, transfer__state="Done", transfer__rental_event="Return",
                lot__isnull=False, done_qty__gt=0,
            ).prefetch_related("lot").order_by("id ASC").all()
            scrapped = await get_model("ScrapOrder").filter(
                rental_line=self.id, state="Done", lot__isnull=False
            ).prefetch_related("lot").order_by("id ASC").all()
        units = [(line.lot, await line.get_qty_in_product_uom(line.done_qty), line.rental_condition) for line in moved]
        units += [(scrap.lot, await scrap.get_qty_in_product_uom(), "Lost") for scrap in scrapped]
        return units

    @Model.calculate()
    async def compute_units_out_summary(self):
        ids = [record.id for record in self if record.id]
        out = await get_model("RentalOrderLine").units_out(line_ids=ids) if ids else {}
        lots = {}
        if out:
            with elevate():
                lots = {
                    lot.id: lot
                    for lot in await get_model("Lot").filter(id__in=list({lot_id for _l, lot_id in out})).all()
                }
        for record in self:
            parts = []
            for (line_id, lot_id), qty in sorted(out.items(), key=lambda item: lots[item[0][1]].name or ""):
                if line_id != record.id:
                    continue
                lot = lots[lot_id]
                parts.append(lot.name if lot.lot_type == "Serial" else f"{lot.name} ({qty:g})")
            record.units_out_summary = summarize_list(parts) if parts else None
