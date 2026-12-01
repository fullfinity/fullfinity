# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import is_zero
from datetime import date


class SaleReturnInventory(Model):
    """Bridge: a confirmed customer return brings goods back into stock.

    Base sales declares `_restock` as a no-op hook and (incorrectly) documents
    that this bridge overrides it — until now it did not, so confirming a return
    issued a credit note but never created any physical movement. This override
    creates an inbound return Transfer, linked per line to the originating sale
    order line. When the warehouse validates that transfer, the signed
    compute_qty_delivered (sale_order_line_inventory) nets the returned quantity
    off the sale line's delivered figure — returns and deliveries share one ledger.

    The transfer is created and confirmed (awaiting receipt); delivered does not
    net until the goods physically arrive and the transfer is marked Done. Kit
    lines restock as their exploded components, mirroring how the delivery was
    created, so the component moves net the kit's delivered count back down.
    """

    __inherit__ = "SaleReturn"

    # The inbound receipt this return raises on confirm (set in `_restock`). Gives the
    # return record a direct link to its physical movement, so a user viewing the return
    # can jump to the receipt instead of digging through the order's mixed deliveries
    # list. Null when the return credited an invoiced-but-undelivered line (no goods to
    # bring back) or the goods aren't stock-tracked.
    receipt = ManyToOne(
        "Transfer",
        related_name="sale_return",
        on_delete="SET NULL",
        description="Return Receipt",
        hint="The inbound transfer that brings the returned goods back into stock",
    )

    # How far the physical side of the return has actually got — the same question the
    # order's Delivery column answers, asked in the opposite direction. Confirming a
    # return issues the credit note immediately, so `state` goes Done the moment it is
    # registered and says nothing about whether the goods ever came back; a warehouse
    # chasing outstanding returns had to open each one and follow its receipt.
    receipt_status = Selection(
        choices=["Nothing to Receive", "To Receive", "Partially Received", "Fully Received"],
        description="Receipt Status",
        hint="How much of the returned goods has physically come back into stock.",
        calculate="compute_receipt_status",
        track=True,
        store=True,
        clone=False,
    )

    @Model.calculate("receipt", "state")
    async def compute_receipt_status(self):
        """Progress of the inbound receipt this return raised.

        Recomputed from the receipt whenever it is (re)linked, and pushed by
        `TransferSales.action_validate` when a leg of that receipt is marked Done —
        the Done transition carries no write to this record, so nothing else would
        trigger it.
        """
        for record in self:
            record.receipt_status = await record._receipt_progress()

    async def _receipt_progress(self):
        """The receipt's standing, measured as demand raised vs. quantity actually received.

        Demand is the ORIGINAL receipt's plans: a short receipt keeps its full demand and
        puts the balance in a backorder, so summing demand across the chain would count the
        remainder twice. Received is the done quantity of every leg that has been *validated*
        — a picker's typed figure is not stock until the transfer is marked Done, exactly as
        the order's delivered quantity counts only Done moves.

        Quantities are compared per (product, unit) rather than as one grand total, so a
        shortfall in one product can never be masked by a surplus in another (nor by two
        products measured in different units).
        """
        if not self.receipt_id:
            # Draft, or a return whose lines were invoiced but never delivered / aren't
            # stock-tracked: `_restock` raised no receipt, so no goods are coming back.
            return "Nothing to Receive"

        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        # The receipt plus every backorder split off it, recursively — a partial receipt's
        # balance is still this return's goods.
        chain_ids = [self.receipt_id]
        frontier = list(chain_ids)
        while frontier:
            rows = await Transfer.filter(backorder_of__in=frontier).all()
            frontier = [row.id for row in rows if row.id not in chain_ids]
            chain_ids.extend(frontier)

        transfers = await Transfer.filter(id__in=chain_ids).all()
        open_legs = any(transfer.state not in ("Done", "Cancelled") for transfer in transfers)
        done_ids = [transfer.id for transfer in transfers if transfer.state == "Done"]

        demand = {}
        for plan in await TransferPlan.filter(transfer=self.receipt_id).all():
            key = (plan.product_variant_id, plan.uom_id)
            demand[key] = demand.get(key, 0.0) + plan.quantity
        if not demand:
            return "Nothing to Receive"

        received = {}
        if done_ids:
            for line in await TransferLine.filter(transfer__in=done_ids).all():
                key = (line.product_variant_id, line.uom_id)
                received[key] = received.get(key, 0.0) + line.done_qty

        roundings = {}
        uom_ids = [uom_id for _variant_id, uom_id in demand if uom_id]
        if uom_ids:
            for uom in await get_model("UoM").filter(id__in=uom_ids).all():
                roundings[uom.id] = uom.rounding

        outstanding = False
        for key, quantity in demand.items():
            remaining = quantity - received.get(key, 0.0)
            if remaining > 0 and not is_zero(remaining, rounding=roundings.get(key[1])):
                outstanding = True
                break
        any_received = any(quantity > 0 for quantity in received.values())

        if not outstanding:
            return "Fully Received"
        if any_received:
            return "Partially Received"
        # Nothing arrived and no leg is still open — the receipt was cancelled, so
        # saying "To Receive" would promise goods nobody is going to bring.
        return "To Receive" if open_legs else "Nothing to Receive"

    async def action_view_receipt(self):
        """Open the inbound receipt transfer this return raised on confirm."""
        await self.fetch_related("receipt")
        if not self.receipt:
            raise UserError(
                "No receipt was created for this return — its lines were invoiced but "
                "never delivered (or aren't stock-tracked), so there are no goods to "
                "bring back into stock."
            )
        return await get_action(model="Transfer", record_id=self.receipt.id)

    async def _restock(self, product_lines):
        # Confirming a return raises a return receipt (customer → stock) — inventory records the person
        # confirming may not be able to read or write (a salesperson or buyer without
        # Inventory). The same narrow elevate() as the order's own delivery cascade: the
        # transfer is the return's consequence, not a window into stock.
        with elevate():
            return await self._restock_to_stock(product_lines)

    async def _restock_to_stock(self, product_lines):
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")

        await self.fetch_related("sale_order", "company")
        order = self.sale_order
        if not order:
            return
        await order.fetch_related("warehouse", "contact", "delivery_address", "company")

        # Build the physical restock plan first (no warehouse needed yet). Each line's
        # restock is capped at what was actually delivered: a return quantity can
        # legitimately exceed delivered (it's capped at max(delivered, invoiced) so an
        # invoiced-but-unshipped line is still returnable for its credit note), but
        # only delivered goods can physically come back. A kit restocks the components
        # that actually shipped (read from the move ledger, scaled to the returned
        # fraction) — never the current BoM, which may have changed since delivery.
        # (variant_id, quantity, sale_line_id, lot_id, description, uom_id) tuples — the
        # quantity in `uom_id`, or in the product's stocking unit when that is None:
        restock_plan = []
        for line in product_lines:
            if not line.product_variant:
                continue
            await line.fetch_related("product_variant", "product_variant__product", "sale_order_line")
            product = line.product_variant.product
            sol = line.sale_order_line
            if not product or not sol:
                continue
            restock_qty = await self._restockable_qty(line)
            if restock_qty <= 0:
                continue
            wording = await get_model("TransferPlan").demand_description(
                line.description, line.product_variant
            )
            if product.is_kit:
                delivered = sol.qty_delivered
                if delivered <= 0:
                    continue
                fraction = restock_qty / delivered
                for variant_id, delivered_qty in (await self._delivered_components(sol)).items():
                    restock_plan.append((variant_id, delivered_qty * fraction, sol.id, None, wording, None))
            elif product.track_inventory:
                restock_plan.extend(await self._restock_entries(line, restock_qty, wording))

        restock_plan = [row for row in restock_plan if row[1] > 0]
        if not restock_plan:
            return  # nothing was physically delivered → credit note only, no transfer

        # There ARE goods to bring back, so the warehouse must be able to receive
        # them. Fail loudly rather than silently skipping — a silent skip would refund
        # money and mark the return Done while stock never returns and delivered never
        # nets back down, leaving the ledgers quietly wrong.
        warehouse = order.warehouse
        if not warehouse:
            raise UserError(
                "Cannot restock the returned goods: this order has no warehouse to "
                "receive them into. Set a warehouse on the order before returning."
            )
        transfer_type = (
            await TransferType.filter(direction="Inbound", warehouse=warehouse)
            .order_by("sequence ASC")
            .first()
        )
        if not transfer_type:
            raise UserError(
                t(
                    "Cannot restock the returned goods: warehouse '{warehouse}' has no "
                    "inbound transfer type configured. Add one before confirming this return.",
                    warehouse=warehouse.name,
                )
            )

        contact = order.delivery_address or order.contact
        company = self.company or order.company
        transfer = await Transfer.create(
            transfer_type=transfer_type.id,
            warehouse=warehouse.id,
            contact=contact.id if contact else None,
            scheduled_date=self.return_date or date.today(),
            origin=f"Return {self.name} ({order.name})",
            company=company.id if company else None,
        )

        for variant_id, quantity, sale_line_id, lot_id, description, uom_id in restock_plan:
            # In the unit the return states it in: half a dozen sold by the dozen is six units
            # coming back, not half of one. (No unit named: the product's own.)
            in_unit = {"uom": uom_id} if uom_id else {}
            await TransferPlan.create(
                transfer=transfer.id,
                product_variant=variant_id,
                quantity=quantity,
                **in_unit,
                sale_line=sale_line_id,
                lot=lot_id,
                # What the return says is coming back, so the receiving desk checks the
                # goods against the reason they were sent back.
                description=description,
            )

        # Inbound receipts reserve nothing (stock arrives, it isn't drawn down),
        # so confirm without reservation.
        await transfer.with_ctx(skip_reservation=True).action_confirm()

        # Link the receipt back to the return so the record can navigate to it, and
        # stamp the standing that link creates ("To Receive") straight away.
        await self.update(receipt=transfer.id)
        await self.sync_receipt_status()

    async def sync_receipt_status(self):
        """Recompute and store `receipt_status`. Called on confirm and whenever a leg of
        the receipt is validated (see `TransferSales.action_validate`)."""
        await self.compute_receipt_status()
        await get_model("SaleReturn").update([self], receipt_status=self.receipt_status)

    async def _restock_entries(self, line, restock_qty, wording=None):
        """Demand entries for one non-kit return line: one per lot/serial coming back.

        A serial-tracked receipt is received unit by unit, and a demand line only carries
        its lot down to the picked line when it asks for exactly one unit — so each
        returned serial gets its own entry of quantity 1 and arrives pre-assigned. A
        lot-tracked return gets one entry per lot with that lot's quantity.

        A line with no lot detail (untracked goods, a kit's components, or a partial
        return raised outside the wizard) yields a single anonymous entry, exactly as
        before: the receipt then asks the warehouse to name the units on arrival, which is
        the only honest answer when the record doesn't know which ones came back.
        """
        sol = line.sale_order_line
        variant_id = line.product_variant.id
        lot_quantities = await line.returned_lot_quantities()
        if not lot_quantities:
            # The return's quantity is in the ORDER LINE's unit (a line sold by the dozen
            # returns dozens), so the receipt asks for it in that unit.
            return [(variant_id, restock_qty, sol.id, None, wording, sol.uom_id)]
        # Lots and serials are counted in the stocking unit; so is what remains to place.
        await sol.fetch_related("uom")
        restock_qty = await line.product_variant.to_stock_uom(restock_qty, sol.uom)

        await line.product_variant.fetch_related("product")
        is_serial = line.product_variant.product.tracking == "Serial"
        entries = []
        budget = restock_qty
        for lot, qty in lot_quantities:
            if budget <= 0:
                break
            take = min(qty or 0.0, budget)
            budget -= take
            if is_serial:
                # One unit per entry so the lot reaches the received line (a serial demand
                # for >1 unit cannot say which serial each unit is).
                for _ in range(int(round(take))):
                    entries.append((variant_id, 1.0, sol.id, lot.id, wording, None))
            else:
                entries.append((variant_id, take, sol.id, lot.id, wording, None))
        # Anything the recorded lots didn't account for still has to come back — the
        # warehouse names those units on arrival. Logged because it means the record's lot
        # detail no longer covers the quantity (e.g. the draft's quantity was raised after
        # the wizard chose which units were coming back).
        if budget > 0:
            entries.append((variant_id, budget, sol.id, None, wording, None))
            logger.info(
                "Return %s line %s: %.2f unit(s) restock without a lot — the recorded "
                "lots cover less than the returned quantity.",
                self.name,
                line.id,
                budget,
            )
        return entries

    async def _restockable_qty(self, line):
        """Physical quantity of a return `line` that may re-enter stock: its return
        quantity capped at the sale line's net delivered quantity. `qty_delivered` is
        the signed move-ledger figure (deliveries add, received returns subtract), so
        this also prevents a second return from restocking beyond what's still out."""
        requested = line.quantity
        if not line.sale_order_line:
            return requested
        await line.fetch_related("sale_order_line")
        delivered = line.sale_order_line.qty_delivered
        return max(0.0, min(requested, delivered))

    async def _delivered_components(self, sale_line):
        """Net delivered quantity per component variant for a (kit) sale line, taken
        from its own move ledger: outbound Done moves add, inbound (return) Done moves
        subtract. This is what actually shipped for the kit, so restocking mirrors the
        real components regardless of any later edit to the kit's BoM."""
        await sale_line.fetch_related(
            "move_lines",
            "move_lines__transfer",
            "move_lines__transfer__transfer_type",
            "move_lines__product_variant",
        )
        balances = {}
        for move in sale_line.move_lines or []:
            transfer = move.transfer
            variant = move.product_variant
            if not transfer or transfer.state != "Done" or not variant:
                continue
            direction = transfer.transfer_type.direction if transfer.transfer_type else None
            sign = -1.0 if direction == "Inbound" else 1.0
            balances[variant.id] = balances.get(variant.id, 0.0) + sign * move.done_qty
        return {vid: qty for vid, qty in balances.items() if qty > 0}
