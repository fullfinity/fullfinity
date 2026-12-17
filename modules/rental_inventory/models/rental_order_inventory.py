# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import is_zero


class RentalOrderInventory(Model):
    """Bridge: record real stock movements when rented goods go out and come back.

    Rental pickup and return are single-step physical handovers, not multi-step
    warehouse picks, so each records its move directly through the engine's
    canonical entry point — ``TransferMove.record()`` — which updates stock levels,
    the cost/stock ledger and lot traceability in one shot.

    A rental is an operating lease: the company keeps the goods on its books while the
    customer has them. So pickup RELOCATES them, from the warehouse's Stock location to its
    On Rent location (see ``WarehouseRental``) — both the company's own, so the move is
    value-neutral and posts no cost of sales and no valuation entry — and a return
    relocates them back. Only a unit that never comes back leaves the books: it is
    scrapped out of On Rent at what it cost, the loss booked as any write-off is.
    Only inventory-tracked products move (services/intangibles don't).

    Goods tracked by serial or lot number are the exception to the single step: a unit with
    an identity has to be NAMED. Their pickup runs through a stock transfer the warehouse
    validates (reservation suggests units, the operator confirms or changes them on the
    transfer's lines, and validating it completes the pickup); their return is a transfer
    raised for exactly the units the Return Items grid names; and a unit lost is written off
    by a scrap order for its lot. Each of those documents names its rental line, so which
    units a rental has out is read from them (``RentalOrderLine.units_out``), never kept as
    a second record.
    """

    __inherit__ = "RentalOrder"

    warehouse = ManyToOne(
        "Warehouse",
        related_name="rental_orders",
        description="Warehouse",
        on_delete="RESTRICT",
        required=True,
        default=lambda self: self.get_default_warehouse(),
    )
    stock_transfer_count = Integer(
        aggregate=Count("stock_transfers"),
        store=False,
        description="Transfers",
    )

    async def get_default_warehouse(self):
        Warehouse = get_model("Warehouse")
        company = None
        # Honor the order's own company when known (provided in create vals or on an
        # existing record) so an order raised for another company defaults to THAT
        # company's warehouse, not the creating user's (which crosses companies).
        if self.company_id:
            await self.fetch_related("company")
            company = self.company
        if not company:
            company = await get_user_company(self)
        if company:
            return await Warehouse.default_for(company.id)
        return None

    async def action_view_stock_transfers(self):
        with elevate():
            ids = list(await get_model("Transfer").filter(rental_order=self.id).values_list("id", flat=True).all())
        if len(ids) == 1:
            return await get_action(model="Transfer", record_id=ids[0])
        return await get_action(identifier="transfer_action", global_filter=f"Q(id__in={ids})")

    def rental_units(self):
        """The serial/lot detail of the return being recorded — ``{rental line id:
        {"returned": [(lot id, qty, condition)], "lost": [(lot id, qty, condition)]}}`` — or
        ``{}`` outside one. The condition is the unit's own (a lost unit's is "Lost").
        A bridge keeping per-unit records (the fleet asset of a lost serial) reads it here."""
        return self.ctx.get("rental_units") or {}

    # =========================================================================
    # PICKUP
    # =========================================================================

    async def _tracked_stock_lines(self):
        """The product lines whose units carry a serial or lot number and move in the
        warehouse — the ones that need a document naming them."""
        await self.fetch_related("lines", "lines__product_variant", "lines__product_variant__product")
        return [
            line
            for line in self.lines or []
            if line.display_type == "Product"
            and line.product_variant
            and line.product_variant.product
            and line.product_variant.product.track_inventory
            and not line.product_variant.product.is_kit
            and line.product_variant.product.tracking != "None"
        ]

    async def _prepare_pickup(self, quantities):
        """Units with a serial or lot number go out on a transfer the warehouse validates,
        naming them. What carries no number in the same pickup goes out at once — each unit
        is with the customer from the moment it is handed over."""
        handover = await super()._prepare_pickup(quantities)
        if handover:
            return handover
        locations = await self._rental_stock_locations()
        if not locations:
            return None
        tracked = [line for line in await self._tracked_stock_lines() if quantities.get(line.id)]
        if not tracked:
            return None
        tracked_ids = {line.id for line in tracked}
        untracked = {line_id: qty for line_id, qty in quantities.items() if line_id not in tracked_ids}
        if untracked:
            await self._complete_pickup(untracked)
        # Raising the handover reaches into inventory, which the rental agent need not be
        # able to write; authorization is the pickup itself.
        with elevate():
            transfer = await self._open_pickup_transfer(tracked, *locations, quantities=quantities)
        return await get_action(model="Transfer", record_id=transfer.id)

    async def _open_pickup_transfer(self, tracked, shelf, on_rent, quantities=None):
        """The pickup transfer still waiting to be validated, or a new one for the tracked
        lines' ``quantities`` (all they have left to collect when None): Stock → On Rent,
        reserved so the warehouse finds units already suggested."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        existing = await Transfer.filter(
            rental_order=self.id, rental_event="Pickup", state__nin=["Done", "Cancelled"]
        ).first()
        if existing:
            return existing
        transfer_type = await self._handover_transfer_type()
        await self.fetch_related("warehouse", "contact")
        transfer = (
            await Transfer.create(
                transfer_type=transfer_type,
                warehouse=self.warehouse,
                source_location=shelf,
                dest_location=on_rent,
                contact=self.contact,
                scheduled_date=self.rental_start,
                origin=self.name,
                rental_order=self,
                rental_event="Pickup",
            )
        )[0]
        for line in tracked:
            qty = (quantities or {}).get(line.id, line.quantity - line.qty_picked_up)
            if qty <= 1e-9:
                continue
            await TransferPlan.create(
                transfer=transfer,
                product_variant=line.product_variant,
                quantity=qty,
                description=line.description,
                rental_line=line,
            )
        await transfer.action_confirm()
        return transfer

    async def _handover_transfer_type(self):
        await self.fetch_related("warehouse")
        transfer_type = await get_model("TransferType").get_internal_transfer_type(warehouse=self.warehouse)
        if not transfer_type:
            raise UserError(
                t(
                    "Warehouse {warehouse} has no internal transfer type to move rented goods with.",
                    warehouse=self.warehouse.name,
                )
            )
        return transfer_type

    # =========================================================================
    # STOCK MOVEMENT HOOKS
    # =========================================================================

    async def _on_picked_up(self, picked_now):
        # Handing goods to the customer is one trusted operation whose cascade
        # reaches into inventory (models the rental agent can't touch), so run the
        # move elevated — authorization is the pickup itself.
        await super()._on_picked_up(picked_now)
        with elevate():
            await self._move_rental_stock("Pickup", quantities=picked_now)

    async def _complete_return(self, returned_now=None, lost_now=None, release_remaining=False, at=None):
        """Settle WHICH tracked units this return names before anything moves.

        Detail handed in (the Return Items grid, as ``rental_units`` in the context) is
        checked against what the rental really has out. A caller that gave none still gets
        an answer when there is only one — every unit out coming back, or every unit out
        lost. Anything else has to be said: guessing which serial a customer kept would
        write off the wrong unit."""
        kwargs = {"release_remaining": release_remaining, "at": at}
        if not await self._rental_stock_locations():
            return await super()._complete_return(returned_now, lost_now, **kwargs)
        units = self.ctx.get("rental_units")
        if units is None:
            units = await self._resolve_units(returned_now, lost_now)
            if units:
                return await self.with_ctx(rental_units=units)._complete_return(returned_now, lost_now, **kwargs)
        else:
            await self._check_units(units, returned_now, lost_now)
        return await super()._complete_return(returned_now, lost_now, **kwargs)

    async def _resolve_units(self, returned_now, lost_now):
        RentalOrderLine = get_model("RentalOrderLine")
        tracked = await self._tracked_stock_lines()
        if not tracked:
            return {}
        out = await RentalOrderLine.units_out(line_ids=[line.id for line in tracked])
        units = {}
        for line in tracked:
            lots = [(lot_id, qty) for (line_id, lot_id), qty in out.items() if line_id == line.id]
            total = sum(qty for _lot, qty in lots)
            # Nothing names a unit's condition here, so each takes the line's own.
            if total <= 1e-9:
                # Nothing of it went out on a document (picked up before the warehouse
                # managed rental stock): nothing moved out, so nothing moves back.
                continue
            lost = (lost_now or {}).get(line.id, 0.0)
            if returned_now is None:
                # "Everything recorded as returned": every unit still out that isn't lost.
                returned = max(0.0, total - lost)
            else:
                returned = returned_now.get(line.id, 0.0)
            if returned <= 1e-9 and lost <= 1e-9:
                continue
            if abs(returned + lost - total) < 1e-6 and (returned <= 1e-9 or lost <= 1e-9):
                units[line.id] = {
                    "returned": [(lot_id, qty, line.return_condition or "Good") for lot_id, qty in lots]
                    if lost <= 1e-9 else [],
                    "lost": [(lot_id, qty, "Lost") for lot_id, qty in lots] if lost > 1e-9 else [],
                }
                continue
            raise UserError(
                t(
                    "Say which serial or lot numbers of {product} came back — record the "
                    "return with Return Items.",
                    product=line.product_variant.name,
                )
            )
        return units

    async def _check_units(self, units, returned_now, lost_now):
        """The named units must be out on this rental, and account for every tracked unit
        the return records."""
        RentalOrderLine = get_model("RentalOrderLine")
        Lot = get_model("Lot")
        tracked = await self._tracked_stock_lines()
        out = await RentalOrderLine.units_out(line_ids=[line.id for line in tracked])
        for line in tracked:
            detail = units.get(line.id) or {}
            if not detail and not any(line_id == line.id for (line_id, _lot) in out):
                # Never went out on a document — see `_resolve_units`.
                continue
            for kind, recorded in (("returned", returned_now), ("lost", lost_now or {})):
                if recorded is None:
                    # "Everything recorded as returned" — no quantity to hold the units to.
                    continue
                named = detail.get(kind) or []
                if abs(sum(unit[1] for unit in named) - recorded.get(line.id, 0.0)) > 1e-6:
                    raise UserError(
                        t(
                            "Name the serial or lot number of every unit of {product} on this return.",
                            product=line.product_variant.name,
                        )
                    )
            taken = {}
            for lot_id, qty, _condition in (detail.get("returned") or []) + (detail.get("lost") or []):
                taken[lot_id] = taken.get(lot_id, 0.0) + qty
            for lot_id, qty in taken.items():
                if qty <= out.get((line.id, lot_id), 0.0) + 1e-6:
                    continue
                lot = await Lot.filter(id=lot_id).first()
                raise UserError(await self.unit_not_out_message(line, lot))

    async def unit_not_out_message(self, line, lot):
        """Why ``lot`` cannot come back on ``line``: it is out on another rental (named),
        or not out at all."""
        RentalOrderLine = get_model("RentalOrderLine")
        name = lot.name if lot else ""
        elsewhere = [
            line_id
            for (line_id, _lot) in await RentalOrderLine.units_out(lot_ids=[lot.id] if lot else [])
            if line_id != line.id
        ]
        if elsewhere:
            with elevate():
                holder = await RentalOrderLine.filter(id=elsewhere[0]).prefetch_related("order").first()
            return t(
                "{lot} is out on {rental}, not on this rental. Record its return there, and "
                "name the unit from this rental that came back.",
                lot=name,
                rental=holder.order.name if holder and holder.order else t("another rental"),
            )
        return t("{lot} is not out on this rental.", lot=name)

    async def _on_returned(self, returned_now=None):
        await super()._on_returned(returned_now)
        with elevate():
            await self._move_rental_stock("Return", quantities=returned_now)
            await self._return_tracked_units()

    async def _on_lost(self, lost_now):
        await super()._on_lost(lost_now)
        with elevate():
            await self._move_rental_stock("Loss", quantities=lost_now)
            await self._write_off_tracked_units()

    def _named_units(self, kind):
        """[(rental line id, lot id, qty, condition)] the return names as ``kind``
        (returned / lost)."""
        return [
            (line_id, lot_id, qty, condition)
            for line_id, detail in self.rental_units().items()
            for lot_id, qty, condition in detail.get(kind) or []
            if qty > 1e-9
        ]

    async def _return_tracked_units(self):
        """Bring the named units home on a return transfer (On Rent → Stock), validated at
        once: the units are in hand, and the transfer is the record of which ones."""
        rows = self._named_units("returned")
        if rows:
            await self._hand_over_named_units("Return", rows)

    async def _hand_over_named_units(self, event, rows):
        """Move named units on a transfer validated at once — the units are in hand and the
        transfer is the record of which ones. ``event`` is "Return" (On Rent → Stock, each
        unit keeping the condition it came back in) or "Pickup" (Stock → On Rent, a swap's
        replacement; the swap has already recorded it on the rental). ``rows`` are
        ``(rental line id, lot id, qty, condition)``."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        RentalOrderLine = get_model("RentalOrderLine")
        shelf, on_rent = await self._rental_stock_locations()
        transfer_type = await self._handover_transfer_type()
        await self.fetch_related("warehouse", "contact")
        vals = dict(
            transfer_type=transfer_type,
            warehouse=self.warehouse,
            contact=self.contact,
            rental_order=self,
            rental_event=event,
        )
        if event == "Return":
            pickup = await Transfer.filter(
                rental_order=self.id, rental_event="Pickup", state="Done"
            ).order_by("id DESC").first()
            # The pickup reversed: nothing to reserve, the named units are what moves.
            vals.update(source_location=on_rent, dest_location=shelf, origin=f"Return {self.name}",
                        is_return=True, return_transfer=pickup)
        else:
            vals.update(source_location=shelf, dest_location=on_rent, origin=f"Swap {self.name}")
        transfer = (await Transfer.create(**vals))[0]
        lines = {
            line.id: line
            for line in await RentalOrderLine.filter(id__in=list({row[0] for row in rows}))
            .prefetch_related("product_variant")
            .all()
        }
        condition_by_plan, lot_by_plan = {}, {}
        for line_id, lot_id, qty, condition in rows:
            line = lines[line_id]
            plan = (
                await TransferPlan.create(
                    transfer=transfer,
                    product_variant=line.product_variant,
                    quantity=qty,
                    lot=lot_id,
                    description=line.description,
                    rental_line=line,
                )
            )[0]
            condition_by_plan[plan.id] = condition
            lot_by_plan[plan.id] = lot_id
        await transfer.action_confirm()
        if event == "Pickup":
            await self._assert_named_units_held(transfer)
        await transfer.fetch_related("lines")
        for move_line in transfer.lines or []:
            vals = {"done_qty": move_line.planned_qty}
            if event == "Return":
                # Each unit keeps the condition it came back in, on the line that moved it.
                vals["rental_condition"] = condition_by_plan.get(move_line.transfer_plan_id)
            elif move_line.lot_id != lot_by_plan.get(move_line.transfer_plan_id):
                # The replacement is the unit named, not whichever one reservation suggested.
                vals["lot"] = lot_by_plan.get(move_line.transfer_plan_id)
            await move_line.update(**vals)
        await transfer.with_ctx(
            skip_validate_wizard=True, create_backorder=False, rental_swap=event == "Pickup"
        ).action_validate()
        return transfer

    async def _assert_named_units_held(self, transfer):
        """A replacement goes out as the units it NAMES, and the transfer has rows only for
        stock it could hold. Anything named it could not hold — the unit is promised to
        another document, or not on the shelf — would otherwise be left behind while the
        swap is recorded whole, so it is refused here, naming what is not free."""
        await transfer.fetch_related("plans")
        plans = list(transfer.plans or [])
        if not plans:
            return
        await get_model("TransferPlan").compute_line_totals(RecordList(plans))
        await RecordList(plans).fetch_related("product_variant", "lot", "uom")
        for plan in plans:
            rounding = plan.uom.rounding if plan.uom else None
            if is_zero(plan.unreserved_quantity, rounding=rounding):
                continue
            raise UserError(
                t(
                    "{product} {unit} is not free to go out: it is held for another "
                    "document or not on the shelf.",
                    product=plan.product_variant.name,
                    unit=plan.lot.name if plan.lot else "",
                )
            )

    async def _on_swapped(self, line, quantity, condition):
        """A unit with a serial or lot number is swapped by name: the one coming back returns
        to the shelf and its replacement goes out, each on a transfer that records which unit
        moved — so the serial history shows both. Units with no number are interchangeable on
        the shelf: one comes back as another goes out, and the stock does not change."""
        await super()._on_swapped(line, quantity, condition)
        if not await self._rental_stock_locations():
            return
        if line.id not in {tracked.id for tracked in await self._tracked_stock_lines()}:
            return
        swap = self.ctx.get("rental_swap") or {}
        returned, replacement = swap.get("returned"), swap.get("replacement")
        await line.fetch_related("product_variant")
        if not returned or not replacement:
            raise UserError(t(
                "Name the serial or lot number of the unit of {product} coming back, and of its "
                "replacement.", product=line.product_variant.name))
        RentalOrderLine = get_model("RentalOrderLine")
        Lot = get_model("Lot")
        if returned == replacement:
            raise UserError(t("A unit can't replace itself — name a different one."))
        out = await RentalOrderLine.units_out(line_ids=[line.id], lot_ids=[returned])
        if out.get((line.id, returned), 0.0) + 1e-6 < quantity:
            raise UserError(await self.unit_not_out_message(line, await Lot.filter(id=returned).first()))
        if await RentalOrderLine.units_out(lot_ids=[replacement]):
            lot = await Lot.filter(id=replacement).first()
            raise UserError(t("{lot} is already out on rent. Pick a unit that is in the warehouse.",
                              lot=lot.name if lot else ""))
        with elevate():
            await self._hand_over_named_units("Return", [(line.id, returned, quantity, condition)])
            await self._hand_over_named_units("Pickup", [(line.id, replacement, quantity, None)])

    async def _write_off_tracked_units(self):
        """Write each named lost unit off On Rent with a scrap order for its lot — booked as
        any write-off is, and the record of which unit was lost."""
        rows = self._named_units("lost")
        if not rows:
            return
        ScrapOrder = get_model("ScrapOrder")
        RentalOrderLine = get_model("RentalOrderLine")
        _shelf, on_rent = await self._rental_stock_locations()
        await self.fetch_related("company")
        scrap_location = await get_model("Location").scrap_location_for(self.company)
        if not scrap_location:
            raise UserError("Set up a scrap location to record rented goods as lost.")
        lines = {
            line.id: line
            for line in await RentalOrderLine.filter(id__in=list({row[0] for row in rows}))
            .prefetch_related("product_variant")
            .all()
        }
        for line_id, lot_id, qty, _condition in rows:
            line = lines[line_id]
            scrap = (
                await ScrapOrder.create(
                    product_variant=line.product_variant,
                    lot=lot_id,
                    quantity=qty,
                    source_location=on_rent,
                    scrap_location=scrap_location,
                    reason="Lost",
                    rental_line=line,
                )
            )[0]
            await scrap.action_validate()

    async def _rental_stock_locations(self):
        """(shelf, on rent) for this order's warehouse, or None when warehouse stock is not
        managed for rentals."""
        # Warehouse stock movement is opt-in (see ConfigurationRental). Off by
        # default: the rental fleet is a pool of its own, not warehouse stock, so
        # pickup/return don't touch on-hand and never fail on "insufficient stock".
        Configuration = get_model("Configuration")
        if not await Configuration.get_config("rental_manage_warehouse_stock", None):
            return None
        await self.fetch_related("warehouse")
        wh = self.warehouse
        if not wh:
            raise UserError("Set a warehouse on the rental before picking up or returning goods.")
        await wh.fetch_related("location_stock")
        if not wh.location_stock:
            raise UserError(
                t("Warehouse {warehouse} has no stock location to rent goods from.", warehouse=wh.name)
            )
        return wh.location_stock, await wh.rental_location()

    async def _move_rental_stock(self, event, quantities=None):
        """Move the order's untracked goods for ``event``: "Pickup" (shelf → On Rent, the
        ordered quantity), "Return" (On Rent → shelf) or "Loss" (On Rent → scrap).
        ``quantities`` is the {line id: qty} of this return or loss — the delta, so a series
        of partial returns never restocks twice. A return with no map moves everything
        recorded as returned. A pickup always says what it handed over. Units with a serial or
        lot number are not moved here: they
        travel on the documents that name them (see the class docstring)."""
        locations = await self._rental_stock_locations()
        if not locations:
            return
        shelf, on_rent = locations

        TransferMove = get_model("TransferMove")
        scrap = None
        if event == "Loss":
            await self.fetch_related("company")
            scrap = await get_model("Location").scrap_location_for(self.company)
            if not scrap:
                raise UserError("Set up a scrap location to record rented goods as lost.")

        await self.fetch_related("lines")
        for line in self.lines or []:
            if line.display_type != "Product" or not line.product_variant:
                continue
            await line.fetch_related("product_variant", "product_variant__product")
            product = line.product_variant.product
            # A kit moves nothing itself — the bundle has no stock, its components do.
            if not product or not product.track_inventory or product.is_kit:
                continue
            if product.tracking != "None":
                continue

            if quantities is not None:
                qty = quantities.get(line.id, 0.0)
            else:
                qty = line.qty_returned - line.qty_lost
            if qty <= 0:
                continue

            if event == "Pickup":
                # Internal between two of the company's own locations: relocated at the
                # value it carries, nothing posted.
                await TransferMove.record(
                    product_variant=line.product_variant, quantity=qty,
                    source_location=shelf, dest_location=on_rent,
                    move_type="Internal", origin=self.name,
                )
            elif event == "Return":
                await TransferMove.record(
                    product_variant=line.product_variant, quantity=qty,
                    source_location=on_rent, dest_location=shelf,
                    move_type="Internal", origin=f"Return {self.name}",
                )
            else:
                # A disposal: the unit leaves the books at the value it carried, booked
                # against the category's inventory adjustment (loss) account. What the
                # customer pays for it is income on the rental invoice, not netted here.
                await TransferMove.record(
                    product_variant=line.product_variant, quantity=qty,
                    source_location=on_rent, dest_location=scrap,
                    move_type="Scrap", origin=f"Lost {self.name}",
                )

    async def action_cancel(self):
        # Cancellation is only allowed pre-pickup (base guard), so no stock has moved and
        # there is nothing to reverse — but a pickup transfer still open holds units
        # reserved for this rental, and has to let them go.
        result = await super().action_cancel()
        with elevate():
            for transfer in await get_model("Transfer").filter(
                rental_order=self.id, rental_event="Pickup", state__nin=["Done", "Cancelled"]
            ).all():
                await transfer.action_cancel()
        return result
