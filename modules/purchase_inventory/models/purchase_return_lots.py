# SPDX-License-Identifier: Apache-2.0
"""Lot/serial identity for vendor returns.

The mirror of the customer-return case: sending tracked goods back to a vendor has to say
WHICH units are going — otherwise the return ships an anonymous quantity, the outbound
reserves whatever the removal strategy happens to pick, and the traceability chain breaks
at exactly the point where a recall or a warranty claim needs it.

Where a customer return picks its units in a wizard, a vendor return IS the editable
document: `_create_return_draft` opens a draft pre-filled with everything returnable, so
the draft carries one line per received lot/serial and the user zeroes (or deletes) the
ones that are staying. Each line then reserves its own lot on the way out.
"""

from fullfinity.engine.base import *


def _with_row_flags(rows):
    """Give every grid row this bridge's four fields, whether or not it names a lot.

    The grid rows are built in memory with defaults skipped (they are never saved), so a
    field the row's vals dict never mentions is absent from the payload the client gets —
    not False, not null. The per-row widget choice is a Q() over `is_serial`, and a
    missing value resolves to null client-side, which is not equal to False either way:
    the serial toggle came out LIVE on the untracked/kit rows it is meaningless for.
    A uniform row shape is what makes those rows read as "quantity, not toggle".
    """
    return [{"lot": None, "lot_name": None, "is_serial": False, "returning": False, **row} for row in rows]


class PurchaseReturnLineLots(Model):
    """A vendor return line stands for one lot/serial of the order line it returns."""

    __inherit__ = "PurchaseReturnLine"

    lot = ManyToOne(
        "Lot",
        related_name="purchase_return_lines",
        description="Lot/Serial",
        on_delete="RESTRICT",
        hint="The specific lot or serial being sent back. Blank for untracked goods.",
    )

    @Model.validate("lot", "quantity")
    async def check_serial_quantity(self):
        """A serial is a single physical unit — it goes back once, whole."""
        if not self.lot:
            return
        await self.fetch_related("lot", "lot__product")
        product = self.lot.product
        if product and product.tracking == "Serial" and (self.quantity) > 1.0:
            raise ValidationError(
                t(
                    "Serial '{lot}' is a single unit, so it cannot be returned with a "
                    "quantity above 1.",
                    lot=self.lot.name,
                )
            )


class PurchaseReturnWizardLineLots(Model):
    """The Return Items grid row gains the lot/serial it stands for."""

    __inherit__ = "PurchaseReturnWizardLine"

    lot = ManyToOne(
        "Lot",
        related_name="purchase_return_wizard_lines",
        description="Lot/Serial",
        on_delete="SET NULL",
    )
    # Denormalised for the grid: a row is built in memory and never saved, so the cell
    # renders from this text instead of resolving a relation client-side.
    lot_name = Char(max_length=100, description="Lot/Serial", readonly=True)
    # Drives the grid's per-row widget choice: a serial row goes back on a toggle (one
    # unit, in or out), every other row on a quantity.
    is_serial = Boolean(default=False, description="Serial Row")
    returning = Boolean(default=False, description="Return")

    async def return_quantity(self):
        """A serial goes back whole or not at all: one unit if the row is marked, else
        nothing. Either input counts — the grid's toggle, or a positive quantity from
        anything that speaks in numbers (the API, an import, a caller that never saw the
        toggle). A serial can only go back once, so both answers cap at 1."""
        if self.is_serial:
            marked = self.returning or (self.quantity) > 0
            return 1.0 if marked else 0.0
        return await super().return_quantity()

    async def return_line_vals(self):
        """Name the lot on the return line built from this row."""
        if self.lot:
            return {"lot": self.lot}
        return await super().return_line_vals()

    @Model.ui_effect("returning")
    async def apply_serial_toggle(self):
        """Mirror the toggle into the quantity cell so the row reads consistently."""
        if self.is_serial:
            self.quantity = 1.0 if self.returning else 0.0


class PurchaseReturnWizardLots(Model):
    """Explode a tracked line into one grid row per received lot/serial."""

    __inherit__ = "PurchaseReturnWizard"

    # A grid column is shown or hidden for the WHOLE list (a ragged grid is not an
    # option), so "does this column apply here at all?" is a question about the grid, not
    # about a row — these answer it. Returning untracked goods should not be read against
    # an empty Lot/Serial column and a toggle that can never apply to anything in it.
    has_lot_rows = Boolean(default=False, description="Has Lot Rows")
    has_serial_rows = Boolean(default=False, description="Has Serial Rows")

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context or {})
        lines = defaults.get("lines") or []
        defaults["has_lot_rows"] = any(line.lot_name for line in lines)
        defaults["has_serial_rows"] = any(line.is_serial for line in lines)
        return defaults

    async def _row_vals_for_line(cls, order, line, remaining):
        base_vals = _with_row_flags(await super()._row_vals_for_line(order, line, remaining))
        await line.fetch_related("product_variant", "product_variant__product")
        product = line.product_variant.product if line.product_variant else None
        if not product or product.tracking == "None" or product.is_kit:
            # Untracked goods have no identity to pick, and a kit's serials belong to its
            # components rather than to the kit line being returned and debited — those
            # units are named when the outbound is picked.
            return base_vals

        received = await line.received_lot_quantities()
        if not received or not base_vals:
            return base_vals

        template = dict(base_vals[0])
        is_serial = product.tracking == "Serial"
        rows = []
        budget = remaining
        for (_variant_id, lot), qty in received.items():
            if budget <= 0:
                break
            row_qty = min(qty, budget)
            budget -= row_qty
            # Pass the Lot RECORD, not its id: a wizard row is serialized straight to the
            # client, and a by-id reference has no name to show in the grid.
            rows.append(
                {
                    **template,
                    "returnable": row_qty,
                    "lot": lot,
                    "lot_name": lot.name,
                    "is_serial": is_serial,
                    "returning": False,
                }
            )
        # Billed but never received units are returnable for their debit note while having
        # no lot to name — keep them as one plain row beside the lot rows.
        if budget > 0:
            rows.append({**template, "returnable": budget})
        return rows


class PurchaseOrderReturnLots(Model):
    """Split a tracked order line's return into one draft line per received lot."""

    __inherit__ = "PurchaseOrder"

    async def _return_line_vals(self, line, vals, segments=None):
        base_vals = await super()._return_line_vals(line, vals, segments)
        if segments:
            # The wizard already said which unit each part is — don't second-guess it.
            return base_vals
        await line.fetch_related("product_variant", "product_variant__product")
        product = line.product_variant.product if line.product_variant else None
        if not product or product.tracking == "None" or product.is_kit:
            # Untracked goods have no identity to name, and a kit's serials belong to its
            # components rather than to the kit line being returned and debited — those
            # units are named when the outbound is picked.
            return base_vals

        received = await line.received_lot_quantities()
        if not received or not base_vals:
            return base_vals

        template = dict(base_vals[0])
        budget = template.get("quantity") or 0.0
        rows = []
        for (_variant_id, lot), qty in received.items():
            if budget <= 0:
                break
            row_qty = min(qty, budget)
            budget -= row_qty
            rows.append({**template, "quantity": row_qty, "lot": lot})
        # Billed but never received units are returnable for their debit note while having
        # no lot to name — keep them as one plain line beside the lot lines.
        if budget > 0:
            rows.append({**template, "quantity": budget})
        return rows
