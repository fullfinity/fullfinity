# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


async def _tracking(variant):
    """The variant's tracking mode — "None", "Lot" or "Serial"."""
    if not variant:
        return "None"
    await variant.fetch_related("product")
    return variant.product.tracking if variant.product else "None"


class RentalReturnWizardLineInventory(Model):
    """A Return Items row names the unit — or the lot — it stands for."""

    __inherit__ = "RentalReturnWizardLine"

    lot = ManyToOne(
        "Lot",
        related_name="rental_return_wizard_lines",
        description="Serial/Lot Number",
        on_delete="SET NULL",
        filter="Q(product__variants=product_variant)",
        hint="The unit (or lot) this row returns. It has to be one this rental has out.",
    )
    is_serial = Boolean(default=False, description="Serial Row")

    @Model.ui_effect("lot")
    async def on_lot_change(self):
        """A unit that is not out on this rental is flagged the moment it is named, with
        where it actually is; one that is takes the quantity it has out."""
        if not self.lot or not self.rental_line:
            return
        await self.fetch_related("rental_line", "rental_line__order", "lot")
        out = await get_model("RentalOrderLine").units_out(line_ids=[self.rental_line.id], lot_ids=[self.lot.id])
        held = out.get((self.rental_line.id, self.lot.id), 0.0)
        if held <= 0:
            raise ValidationError(await self.rental_line.order.unit_not_out_message(self.rental_line, self.lot))
        self.quantity_out = held
        if self.qty_returned > held:
            self.qty_returned = held

    async def _assert_valid(self):
        await super()._assert_valid()
        if self.is_serial and self.qty_returned not in (0, 0.0, 1, 1.0):
            raise ValidationError(
                t(
                    "{name} is one unit with a serial number: return it (1) or leave it out (0).",
                    name=self.lot.name if self.lot else (self.description or ""),
                )
            )


class RentalReturnWizardInventory(Model):
    """One grid row per unit (serial) or per lot the rental has out, so the return names
    exactly what came back — and what did not."""

    __inherit__ = "RentalReturnWizard"

    # A grid column is shown or hidden for the whole list, so whether the Serial/Lot column
    # applies is answered here, for the grid, not per row.
    has_lot_rows = Boolean(default=False, description="Has Serial/Lot Rows")

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context or {})
        defaults["has_lot_rows"] = any(row.lot for row in defaults.get("lines") or [])
        return defaults

    async def _row_vals_for_line(cls, order, line, remaining):
        # Every row carries the bridge's fields, named or not: rows are built with defaults
        # skipped, and a field absent from the payload is neither False nor empty to a rule.
        rows = [{"lot": None, "is_serial": False, **row} for row in await super()._row_vals_for_line(order, line, remaining)]
        tracking = await _tracking(line.product_variant)
        if tracking == "None" or not rows or not await order._rental_stock_locations():
            return rows
        out = await get_model("RentalOrderLine").units_out(line_ids=[line.id])
        if not out:
            return rows
        lots = {lot.id: lot for lot in await get_model("Lot").filter(id__in=[lot_id for _l, lot_id in out]).all()}
        template = rows[0]
        named = []
        for (_line_id, lot_id), qty in sorted(out.items(), key=lambda item: lots[item[0][1]].name or ""):
            named.append(
                {
                    **template,
                    # The record, not its id — the row is never re-queried for a label.
                    "lot": lots[lot_id],
                    "is_serial": tracking == "Serial",
                    "quantity_out": qty,
                    "qty_returned": qty,
                }
            )
        return named

    async def _record_return(self, order, returned_now, lost_now):
        """Pass the units the rows name along with the quantities."""
        units = {}
        tracked = False
        for row in self.lines or []:
            if not row.rental_line:
                continue
            if row.lot:
                tracked = True
            elif await _tracking(row.product_variant) != "None":
                tracked = True
            if not row.lot or row.qty_returned <= 0:
                continue
            kind = "lost" if row.return_condition == "Lost" else "returned"
            detail = units.setdefault(row.rental_line.id, {"returned": [], "lost": []})
            detail[kind].append((row.lot.id, row.qty_returned, row.return_condition or "Good"))
        if not tracked:
            return await super()._record_return(order, returned_now, lost_now)
        return await super()._record_return(order.with_ctx(rental_units=units), returned_now, lost_now)
