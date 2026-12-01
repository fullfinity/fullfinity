# SPDX-License-Identifier: Apache-2.0
"""Lot/serial identity for customer returns.

Base sales returns a *quantity*: "3 of this order line come back". For tracked goods that
is not enough — a serial is a specific physical unit, so a return has to say which serials
are coming back, and the inbound receipt has to be raised against those exact ones.
Otherwise the traceability chain breaks at the return: the units are marked as sold and
gone, the restock receipt asks the warehouse to receive "3 unnamed units", and nothing
connects the returned serials to the customer they came back from.

This bridge adds that identity in three places:

* the Return Items grid lists one row per delivered lot/serial (``_row_vals_for_line``),
  so the user picks *which* units come back rather than typing a bare quantity;
* the created return stores them (``SaleReturnLineLot``), so the record itself is the
  audit trail of which serials the customer sent back;
* the restock receipt raises one demand line per lot (``_restock_entries``), so the
  receipt arrives pre-assigned to those lots instead of blank.
"""

from fullfinity.engine.base import *
from fullfinity.engine.utils import compare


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


class SaleReturnLineLot(Model):
    """One lot/serial coming back on a return line, with the quantity of it.

    A serial is always quantity 1 (it is a single physical unit); a lot carries however
    much of that batch is being returned. One collection covers both, so nothing
    downstream has to branch on the tracking mode to read what came back.
    """

    _verbose_name = "Returned Lot/Serial"
    _name_field = "lot"

    sale_return_line = ManyToOne(
        "SaleReturnLine",
        related_name="lots",
        required=True,
        description="Return Line",
        on_delete="CASCADE",
    )
    lot = ManyToOne(
        "Lot",
        related_name="sale_return_line_lots",
        required=True,
        description="Lot/Serial",
        on_delete="RESTRICT",
    )
    quantity = Float(default=0.0, description="Quantity", hint="Quantity of this lot coming back (always 1 for a serial)", precision="uom__rounding", suffix_field="uom")
    company = ManyToOne(
        "Company",
        related_name="sale_return_line_lots",
        description="Company",
        on_delete="RESTRICT",
        related_field="sale_return_line__sale_return__company",
    )
    # Unit the quantities on this record are measured in — derived from the product so
    # an amount is never shown as a bare number in a unit the reader has to guess.
    uom = ManyToOne(
        "UoM",
        related_name="sale_return_line_lots",
        description="Unit of Measure",
        related_field="sale_return_line__product_variant__uom",
        store=False,
        on_delete="SET NULL",
    )

    @Model.validate("lot", "quantity")
    async def check_serial_quantity(self):
        """A serial is one unit — it cannot come back 2.5 times."""
        if not self.lot:
            return
        await self.fetch_related("lot", "lot__product")
        product = self.lot.product
        if product and product.tracking == "Serial" and (self.quantity) != 1.0:
            raise ValidationError(
                t(
                    "Serial '{lot}' is a single unit, so it can only be returned with a quantity of 1.",
                    lot=self.lot.name,
                )
            )


class SaleReturnLineLotsInventory(Model):
    """Read-only summary of the lots/serials a return line brings back.

    Shown as a column on the return's line grid so the record reads as "3 × Widget:
    SN-00008, SN-00009, SN-00010" without opening anything.
    """

    __inherit__ = "SaleReturnLine"

    lot_summary = Char(
        max_length=255,
        calculate="compute_lot_summary",
        store=False,
        description="Lots/Serials",
        hint="The lot or serial numbers being returned on this line",
    )

    @Model.calculate("lots", "lots__lot")
    async def compute_lot_summary(self):
        for record in self:
            names = [rl.lot.name for rl in (record.lots or []) if rl.lot]
            record.lot_summary = ", ".join(names)

    async def returned_lot_quantities(self):
        """``[(Lot, qty)]`` this line brings back, or ``[]`` when it carries no lot detail.

        Falls back to the line's own delivered lots when the return takes back everything
        that is still out: the attribution is then unambiguous (there is nothing else the
        returned units could be), which keeps a return raised outside the wizard — an
        import, a script, ``_create_return_draft()`` with no map — from losing traceability
        it could have had for free. A partial return with no explicit lots stays empty
        rather than guessing; those units get named when the receipt is processed.
        """
        await self.fetch_related("lots", "lots__lot", "sale_order_line")
        if self.lots:
            # Ordered by lot number so the outcome is stable and readable if the set has to
            # be truncated later (a draft return whose quantity was lowered after the
            # wizard named the units restocks the first N of them, not an arbitrary N).
            recorded = [(rl.lot, rl.quantity) for rl in self.lots if rl.lot]
            return sorted(recorded, key=lambda pair: pair[0].name or "")
        sol = self.sale_order_line
        if not sol:
            return []
        delivered = await sol.delivered_lot_quantities()
        if not delivered:
            return []
        total = sum(delivered.values())
        if compare(total, self.quantity) != 0:
            return []
        return [(lot, qty) for (_variant_id, lot), qty in delivered.items()]


class SaleOrderLineReturnLots(Model):
    """Per-lot delivered balances for a sale line, read from its own move ledger."""

    __inherit__ = "SaleOrderLine"

    async def _pending_delivery_returns(self, exclude_return_id=None):
        """With inventory, `qty_delivered` IS the signed move ledger: a return receipt
        that has been received already subtracted itself from it. Only returns whose goods
        haven't physically arrived are still pending — counting a received one again would
        make units that are demonstrably still with the customer unreturnable."""
        # Whether the return has settled is read off its receipt (Inventory), which the
        # person returning may not be able to read; skipped silently, it would then
        # raise "not fetched". A quantity is computed from it, nothing is shown.
        with elevate():
            await self.fetch_related(
                "return_lines", "return_lines__sale_return", "return_lines__sale_return__receipt"
            )
        pending = 0.0
        for rl in self._live_return_lines(exclude_return_id):
            receipt = rl.sale_return.receipt
            if receipt and receipt.state == "Done":
                continue
            pending += rl.quantity
        return pending

    async def delivered_lot_quantities(self):
        """``{(variant_id, Lot): qty}`` still out for this line, per lot.

        Outbound Done moves add, inbound (return) Done moves subtract — the same signed
        read of the move ledger that ``qty_delivered`` is, only grouped by lot. So a lot
        already returned drops out on its own, and a serial can never be returned twice.
        Moves with no lot (untracked goods, or tracked goods received without one) are
        skipped: there is no identity to carry.
        """
        await self.fetch_related(
            "move_lines",
            "move_lines__transfer",
            "move_lines__transfer__transfer_type",
            "move_lines__product_variant",
            "move_lines__lot",
        )
        balances = {}
        lots_by_key = {}
        for move in self.move_lines or []:
            transfer = move.transfer
            variant = move.product_variant
            lot = move.lot
            if not transfer or transfer.state != "Done" or not variant or not lot:
                continue
            direction = transfer.transfer_type.direction if transfer.transfer_type else None
            sign = -1.0 if direction == "Inbound" else 1.0
            key = (variant.id, lot.id)
            lots_by_key[key] = (variant.id, lot)
            balances[key] = balances.get(key, 0.0) + sign * move.done_qty
        return {lots_by_key[key]: qty for key, qty in balances.items() if qty > 0}


class SaleReturnWizardLineLots(Model):
    """The Return Items grid row gains the lot/serial it stands for."""

    __inherit__ = "SaleReturnWizardLine"

    lot = ManyToOne(
        "Lot",
        related_name="sale_return_wizard_lines",
        description="Lot/Serial",
        on_delete="SET NULL",
    )
    # Denormalised for the grid: a row is built in memory and never saved, so the cell
    # renders from this text instead of resolving a relation client-side.
    lot_name = Char(max_length=100, description="Lot/Serial", readonly=True)
    # Drives the grid's per-row widget choice: a serial row is returned with a toggle
    # (one unit, in or out), every other row with a quantity.
    is_serial = Boolean(default=False, description="Serial Row")
    returning = Boolean(default=False, description="Return")

    async def return_quantity(self):
        """A serial comes back whole or not at all: one unit if the row is marked for
        return, nothing otherwise.

        Either input counts — the grid's toggle, or a positive quantity from anything
        that speaks in numbers (the API, an import, a caller that never saw the toggle).
        A serial can still only come back once, so both answers cap at 1.
        """
        if self.is_serial:
            marked = self.returning or (self.quantity) > 0
            return 1.0 if marked else 0.0
        return await super().return_quantity()

    @Model.ui_effect("returning")
    async def apply_serial_toggle(self):
        """Mirror the toggle into the quantity cell so the row reads consistently
        (and so anything downstream that looks at `quantity` sees the same answer)."""
        if self.is_serial:
            self.quantity = 1.0 if self.returning else 0.0


class SaleReturnWizardLots(Model):
    """Explode a tracked line into one grid row per delivered lot/serial."""

    __inherit__ = "SaleReturnWizard"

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
            # Untracked goods have no identity to pick. A kit's serials belong to its
            # components, not to the kit line the user returns and is credited for, so its
            # units are named when the receipt is processed (see `_restock_entries`).
            return base_vals

        delivered = await line.delivered_lot_quantities()
        if not delivered or not base_vals:
            return base_vals

        template = dict(base_vals[0])
        is_serial = product.tracking == "Serial"
        rows = []
        budget = remaining
        for (_variant_id, lot), qty in delivered.items():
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
        # Invoiced but never delivered units are returnable for their credit note while
        # having no lot to name — keep them as one plain row alongside the lot rows.
        if budget > 0:
            rows.append({**template, "returnable": budget})
        return rows

    async def _record_returned_units(self, sale_return):
        """Store the lot/serial each grid row named onto the return's lines."""
        SaleReturnLineLot = get_model("SaleReturnLineLot")
        await sale_return.fetch_related("lines", "lines__sale_order_line")
        return_line_by_sol = {
            rl.sale_order_line.id: rl for rl in (sale_return.lines or []) if rl.sale_order_line
        }
        # The created return line is capped at what is returnable, which can be less than
        # the grid asked for — so lots are recorded against a budget and never sum past
        # the quantity actually being returned.
        budgets = {rl.id: rl.quantity for rl in (sale_return.lines or [])}
        for wl in self.lines or []:
            qty = await wl.return_quantity()
            if qty <= 0 or not wl.lot or not wl.sale_order_line:
                continue
            return_line = return_line_by_sol.get(wl.sale_order_line.id)
            if not return_line:
                continue
            allowed = min(qty, budgets.get(return_line.id, 0.0))
            if allowed <= 0:
                continue
            budgets[return_line.id] -= allowed
            await SaleReturnLineLot.create(
                sale_return_line=return_line.id,
                lot=wl.lot.id,
                quantity=allowed,
            )
