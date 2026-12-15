# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import is_zero, rounding_to_digits


class TransferLine(Model):
    """
    Transfer line - a single product/variant being transferred.

    Like StockLevel, TransferLine is variant-centric: product_variant is the primary reference.
    The product field is a computed related field from the variant for convenience.
    """

    _verbose_name = "Transfer Line"
    _name_field = "product_variant"
    _order_by = ["sequence ASC", "id ASC"]

    transfer = ManyToOne(
        "Transfer",
        related_name="lines",
        required=True,
        description="Transfer",
        on_delete="CASCADE",
    )
    # Link to the demand-level plan (if created via explosion)
    transfer_plan = ManyToOne(
        "TransferPlan",
        related_name="lines",
        description="Transfer Plan",
        on_delete="SET NULL",
        hint="The demand-level plan this line was exploded from.",
    )
    # 1:1 link to stock reservation (for outbound transfers)
    reservation = ManyToOne(
        "StockReservation",
        related_name="transfer_line",
        description="Reservation",
        on_delete="SET NULL",
        hint="The stock reservation for this line.",
    )

    # Related field to access parent transfer's state for view conditions
    transfer_state = Char(
        max_length=20,
        description="Transfer State",
        related_field="transfer__state",
        store=False,
    )
    # Related field to access parent transfer's company (for ctx passing to inline creates)
    company = ManyToOne(
        "Company",
        related_name="transfer_lines_company",
        description="Company",
        related_field="transfer__company",
        store=False,
        on_delete="RESTRICT",
    )
    sequence = Integer(default=10, description="Sequence")

    # Primary reference - the variant (required, like StockLevel)
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="transfer_lines",
        required=True,
        description="Product",
        on_delete="RESTRICT",
        hint="The specific product variant to transfer.",
    )

    # Related field to product template (for convenience/filtering)
    product = ManyToOne(
        "Product",
        related_name="transfer_lines",
        description="Product Template",
        on_delete="RESTRICT",
        related_field="product_variant__product",
        store=False,
        hint="Product template (computed from variant).",
    )

    # Carried down from the demand row it was exploded from (see TransferPlan.description)
    # so the operation the picker actually works from still says what was ordered, not
    # just which SKU it resolves to. Copied rather than read through `transfer_plan`
    # because a line can exist without one — a row added by hand on a manual transfer.
    description = Text(
        description="Description",
        hint="How the goods were described on the source document.",
    )
    # NOT "Qty Reserved", which is what this said and what it is only sometimes. A line on
    # a `None`-policy type, a return, or a "To Order" plan is created with the demanded
    # quantity and NO reservation at all (see `Transfer._explode_plans`) — so the old label
    # reported 60 units reserved against nothing, with a blank lot beside it that the label
    # made look like a bug in the reservation rather than the absence of one.
    # Packs × pack size when the line counts in packs (`compute_planned_qty`); otherwise
    # whatever the caller says it covers.
    planned_qty = Float(
        precision="uom__rounding",
        description="Quantity",
        hint="How much this line covers. On a transfer that reserves stock, this is the "
        "quantity held for it.",
        suffix_field="uom",
        calculate="compute_planned_qty",
        store=True,
        readonly=False,
    )
    # What is ACTUALLY held for this line, as opposed to what it is planned to move. The
    # two agree on an ordinary pick — a line is 1:1 with its reservation — and diverge
    # exactly where the old "Qty Reserved" label misled: a return, a `None`-policy type or
    # a "To Order" plan carries its quantity with no reservation behind it at all, and read
    # 60 units "reserved" against a blank lot. Reading the claim itself cannot lie: there
    # is either a reservation or there is not.
    reserved_qty = Float(
        default=0.0,
        precision="uom__rounding",
        suffix_field="uom",
        readonly=True,
        calculate="compute_reserved_qty",
        store=False,
        description="Reserved",
        hint="Stock actually held for this line. Zero on a transfer that reserves none — a "
        "return, a line whose goods are on order, or a type with no reservation policy.",
    )
    # What the grid actually shows: "18/60" — held out of planned, in one column. The two
    # numbers are one measurement and neither is editable, so two columns spent width to say
    # something a single reading says better, and a lone "60" was what made a line with
    # nothing behind it indistinguishable from a fully covered one.
    #
    # A bare quantity where reservation is not part of the story: on a receipt or a return
    # nothing is ever held, so "0/60" would report an absence that is not a shortfall.
    reserved_summary = Char(
        max_length=64,
        readonly=True,
        calculate="compute_reserved_qty",
        store=False,
        description="Reserved",
        hint="How much of this line's quantity is actually held. Zero on a line whose goods "
        "are on order, or on a transfer type that reserves nothing.",
    )
    # Whether splitting this row could express anything — the Split Line action's gate.
    #
    # A field rather than a view rule because the answer is half row and half setting, and
    # the view cannot combine those: `visible` is per row, `visible_setting` REMOVES the node
    # for everyone, so "lot-tracked OR multi-location" has no spelling up there.
    can_split = Boolean(
        default=False,
        readonly=True,
        calculate="compute_can_split",
        store=False,
        description="Can Be Split",
        hint="A split gives each part something the others do not have. With no lots and one "
        "location there is nothing to tell two halves apart.",
    )
    # The same reading as a colour, so a grid can be scanned rather than read: nothing held
    # is red, part of it orange, all of it green. Blank where reservation is not part of the
    # story (a receipt, a return) — there the summary is a plain quantity and a colour would
    # be inventing a problem.
    reserved_color = Char(
        max_length=16,
        readonly=True,
        calculate="compute_reserved_qty",
        store=False,
        description="Reserved Status Colour",
    )
    done_qty = Float(
        default=0.0,
        precision="uom__rounding",
        description="Qty Done",
        suffix_field="uom",
        hint="Actually processed quantity",
    )
    # A tick for "picked as planned", so a partial pick is typed only where it differs: a
    # line taken in full is one click instead of retyping its quantity into Qty Done.
    #
    # Not a flag of its own. It READS Qty Done (ticked once the line's pick quantity is
    # done) and its setter WRITES Qty Done, so "how much was picked" keeps one answer: a
    # stored flag could be ticked over 0 done, or left clear over a full quantity, and
    # validation would have to choose which one to believe.
    picked = Boolean(
        default=False,
        calculate="compute_picked",
        setter="set_picked",
        store=False,
        description="Picked",
        hint="Tick when this line was picked in full: it fills Qty Done with the line's "
        "quantity. Clear it to set Qty Done back to zero.",
    )
    # Whether there is anything to tick: the same rule Mark All Done uses (`pick_quantity`).
    can_pick = Boolean(
        default=False,
        readonly=True,
        calculate="compute_picked",
        store=False,
        description="Can Be Picked",
    )
    uom = ManyToOne(
        "UoM",
        related_name="transfer_lines",
        description="Unit of Measure",
        on_delete="RESTRICT",
        calculate="compute_uom",
        store=True,
        readonly=False,
    )

    # Lot tracking
    lot = ManyToOne(
        "Lot",
        related_name="transfer_lines",
        description="Lot/Serial",
        on_delete="RESTRICT",
        hint="Required for products with lot or serial tracking",
        filter="Q(product=product_variant__product)",
    )
    lot_name = Char(
        max_length=100,
        description="Lot/Serial Name",
        hint="Enter or generate a lot/serial number name. Resolved to a Lot record on validation.",
    )
    # The product's tracking mode and expiry toggle, surfaced directly on the line so the
    # lot/date cells' rules can evaluate them per row. A M2O serializes only {id, name},
    # so `product_variant__product__tracking` never reaches the renderer — these proxies
    # do (same reason Product carries a `costing_method` proxy). A list column is shown or
    # hidden for the WHOLE list, so per-row gating has to run on `readonly`, and that needs
    # the value on the row.
    tracking = Selection(
        choices=["None", "Lot", "Serial"],
        description="Tracking",
        related_field="product_variant__product__tracking",
        store=False,
        readonly=True,
    )
    use_expiration_dates = Boolean(
        default=False,
        description="Tracks Expiry",
        related_field="product_variant__product__use_expiration_dates",
        store=False,
        readonly=True,
    )

    # Receipt-side capture of what is printed on the carton. The product's shelf life can
    # only ever estimate these; the supplier's own dates are the truth, and this is the
    # only moment an operator has them in hand. Applied to the Lot when `lot_name` is
    # resolved at validation — an entered date beats the derived one.
    lot_expiration_date = Date(
        description="Expiration Date",
        hint="Expiry date printed on the goods received. Leave blank to derive it from "
        "the product's shelf life.",
    )
    lot_manufacturing_date = Date(
        description="Manufacturing Date",
        hint="Production date printed on the goods received. Used as the start of the "
        "shelf life when no expiry date is given.",
    )

    # Optional per-line location overrides
    source_location = ManyToOne(
        "Location",
        related_name="transfer_lines_source",
        description="Source Location",
        on_delete="SET NULL",
        hint="Optional source location override for this line",
        filter="Q(location_type__neq='Group')",
    )
    dest_location = ManyToOne(
        "Location",
        related_name="transfer_lines_dest",
        description="Destination Location",
        on_delete="SET NULL",
        hint="Optional destination location override for this line",
        filter="Q(location_type__neq='Group')",
    )

    # Package tracking
    result_package = ManyToOne(
        "Package",
        related_name="transfer_lines_dest",
        description="Destination Package",
        on_delete="SET NULL",
        hint="Package to put the product in after transfer",
    )
    source_package = ManyToOne(
        "Package",
        related_name="transfer_lines_source",
        description="Source Package",
        on_delete="SET NULL",
        hint="Package containing the product before transfer",
    )

    # Owner tracking (consignment)
    owner = ManyToOne(
        "Contact",
        related_name="transfer_lines_owner",
        description="Owner",
        on_delete="SET NULL",
        hint="Owner of the stock for consignment flows",
    )

    # Product packaging (logical units like "Box of 12")
    packaging = ManyToOne(
        "ProductPackaging",
        related_name="transfer_lines",
        description="Packaging",
        on_delete="SET NULL",
        hint="Product packaging unit (e.g., Box of 12, Carton of 48)",
    )
    packaging_qty = Float(
        default=0.0,
        precision=3,
        description="Packs",
        hint="Number of packs. Quantity = packs × pack size.",
        suffix_field="uom",
    )

    async def packs_for(self, quantity):
        """The pack count `quantity` units represent on this line's packaging.

        Used when a line's work is carried onto another document (a return, a next leg):
        the pack count has to follow the quantity actually moving, not the line's own.
        """
        if not self.packaging_id:
            return 0.0
        await self.fetch_related("packaging")
        pack_size = self.packaging.qty
        return (quantity or 0.0) / pack_size if pack_size else 0.0

    # Computed
    remaining_qty = Float(
        default=0.0,
        precision="uom__rounding",
        description="Remaining",
        calculate="compute_remaining_qty",
        store=False,
        suffix_field="uom",
    )
    reservation_status = Char(
        max_length=50,
        description="Reserved",
        calculate="compute_reservation_status",
        store=False,
    )

    async def demand_link_vals(self):
        """The demand-origin links this line carries — the line-level twin of
        `TransferPlan.demand_link_vals`.

        A bridge that hangs a document-line FK on TransferPlan names the SAME field on
        TransferLine (that is what lets a line inherit its plan's link at create time),
        and reports it here by CHAINING super(). Reporting it makes an unlinked line
        detectable, which is how the repair pass tells a line that never had a link from
        one that legitimately has none.
        """
        return {}

    def links_from_plan(cls):
        """The document-line links a new line takes from its plan, by field name.

        A bridge that hangs a document-line FK on both TransferPlan and TransferLine adds
        its name here by CHAINING (`return super().links_from_plan() + ("sale_line",)`).
        `take_links_from_plans` then fills them for every line being created, before the
        INSERT. Each bridge used to copy its link AFTER the create instead, line by line:
        a read of the plan and a second write per line per bridge — and the write set off
        the linked document's recomputes once more — which was most of what confirming a
        sale order cost.
        """
        return ()

    async def take_links_from_plans(cls, records):
        """Fill each line's `links_from_plan()` from its plan, unless the caller named one.

        One query for the whole create. Extended by CHAINING where a link can also be
        derived from another one (a dropship line's sale line, from its purchase line).
        """
        names = cls.links_from_plan()
        if not names:
            return
        wanted = {}
        for record in records:
            plan = record.get("transfer_plan")
            if not plan or all(record.get(name) for name in names):
                continue
            if isinstance(plan, int):
                plan_id = plan
            elif isinstance(plan, dict):
                plan_id = plan.get("id")
            else:
                plan_id = plan.id
            if plan_id:
                wanted.setdefault(plan_id, []).append(record)
        if not wanted:
            return
        rows = await get_model("TransferPlan").filter(id__in=list(wanted)).include_archived().values("id", *names).all()
        for row in rows:
            for record in wanted.get(row["id"], ()):
                for name in names:
                    if not record.get(name) and row.get(name):
                        record[name] = row[name]

    async def create(cls, records):
        await cls.take_links_from_plans(records)
        result = await super().create(records)
        await cls._maybe_start_transfers(result)
        return result

    async def update(cls, records, **vals):
        # Re-assigning the lot is not a plain field write: the reservation is a claim on ONE
        # lot's stock, so it has to follow the user's choice. Every write that names `lot` is
        # handed to the sync, which keys on the invariant — "the reservation sits on the lot
        # the line names" — rather than on a before/after compare, because an instance-style
        # update has already applied the new value by the time this runs. That invariant is
        # also what makes the sync re-entrant-safe: code that moves a reservation and then
        # relabels its line (a tracking change) leaves the two in agreement, so the sync sees
        # nothing to do, and the sync's own writes never name `lot`.
        relotted = list(records) if "lot" in vals else []

        result = await super().update(records, **vals)

        for line in relotted:
            await line._sync_reservation_to_lot()
        # A recorded pick (done_qty > 0) is what "starts" the parent transfer.
        # Only bother when done_qty was actually touched.
        if "done_qty" in vals:
            await cls._maybe_start_transfers(records)
        return result

    async def _sync_reservation_to_lot(self):
        """Make this line's reservation agree with the lot it now names.

        The lot on an outbound line states WHICH stock this pick takes, so the reservation
        moves with it: clearing the lot releases the claim (the line holds nothing and the
        transfer falls back to Waiting), naming a different lot re-reserves the same quantity
        from that lot. Leaving the old reservation in place is what makes a line report stock
        reserved against a lot it no longer names — while that stock stays unavailable to
        every other document.
        """
        StockReservation = get_model("StockReservation")
        await self.fetch_related("transfer", "product_variant", "lot", "reservation", "source_location", "owner")
        # Compare the RECORDS, not the `_id` shortcuts: a relation just written by this same
        # update still reads its old id, while the record itself is the new value.
        lot = self.lot
        reservation = self.reservation
        if reservation:
            await reservation.fetch_related("lot")
        if reservation and (reservation.lot.id if reservation.lot else None) == (lot.id if lot else None):
            # Already in agreement — the common case (a write that merely carried `lot` along
            # unchanged), and why a mid-pick line stays editable in every other respect.
            return
        if not reservation and not lot:
            return

        transfer = self.transfer
        await transfer.fetch_related("transfer_type", "source_location")
        if not self._holds_reserved_stock(transfer):
            return

        if reservation and reservation.state == "Partially Consumed":
            raise UserError(
                t(
                    "'{transfer}' is already being picked from lot '{lot}' ({done} of {qty} handled). "
                    "Finish or cancel that pick before changing the lot.",
                    transfer=transfer.name,
                    lot=reservation.lot.name if reservation.lot else "",
                    done=f"{(reservation.quantity_consumed):g}",
                    qty=f"{(reservation.quantity):g}",
                )
            )

        location = self.source_location or transfer.source_location
        held = reservation if (reservation and reservation.state == "Reserved") else None
        target_qty = await self._reservation_target_qty(held)
        if held:
            await held.fetch_related("location")
            location = held.location or location

        if not lot or target_qty <= 0:
            # Lot cleared: the line stays on the transfer holding nothing. The demand lives on
            # its plan, so the transfer goes back to Waiting with Reserve still available.
            if held:
                await held.release()
                await self.update(reservation=None, planned_qty=0)
            await self._refresh_transfer_availability(transfer)
            return

        if not location:
            raise UserError(
                t(
                    "Set a source location on '{transfer}' before assigning a lot — "
                    "there is nowhere to reserve '{lot}' from.",
                    transfer=transfer.name,
                    lot=lot.name,
                )
            )

        reservations = await StockReservation.reserve_stock(
            product_variant=self.product_variant,
            location=location,
            # In the variant's UoM — reserve_stock measures against stock levels, while
            # target_qty is this line's own demand (see the UoM boundary on TransferPlan).
            quantity=await self.get_qty_in_product_uom(target_qty),
            lot=lot,
            owner=self.owner,
            origin_model="Transfer",
            origin_id=transfer.id,
            origin_line_model="TransferPlan",
            origin_line_id=self.transfer_plan_id,
            origin_reference=transfer.name,
            allow_partial=True,
            priority=transfer.priority,
        )
        # Back into this line's UoM to weigh against what it asked for and to report.
        reserved = await self.qty_from_product_uom(sum(r.quantity for r in reservations))
        short = reserved < target_qty and not is_zero(target_qty - reserved)
        if held and short:
            # A line that was already holding stock must not silently end up holding less:
            # the user named this lot for this pick, so a lot that cannot cover it is their
            # call to make. The new lot was secured BEFORE the old claim was dropped, so
            # undoing just this attempt leaves the line exactly as it was — this does not
            # lean on the caller unwinding the transaction.
            for partial in reservations:
                await partial.release()
            raise UserError(
                t(
                    "Lot '{lot}' has only {available} of '{product}' available at '{location}' — "
                    "{requested} is needed for this line.",
                    lot=lot.name,
                    available=f"{reserved:g}",
                    product=self.product_variant.name,
                    location=location.complete_name or location.name,
                    requested=f"{target_qty:g}",
                )
            )

        if not reservations:
            # Held nothing, and the lot has nothing to give: the line keeps the lot the user
            # chose and stays unreserved. Refusing here would block assigning a lot to a
            # deliberately-unreserved line, and there is nothing to lose by taking none.
            await self._refresh_transfer_availability(transfer)
            return

        # The new lot is secured — only now let go of the old one.
        if held:
            await held.release()

        # 1:1 line ↔ reservation, exactly as an explosion produces: this line takes the first,
        # and a reservation that had to be split across locations gets a line of its own.
        first = reservations[0]
        await first.fetch_related("location")
        await self.update(
            reservation=first,
            planned_qty=await self.qty_from_product_uom(first.quantity),
            source_location=first.location or location,
        )
        TransferLine = get_model("TransferLine")
        for extra in reservations[1:]:
            await extra.fetch_related("location", "lot")
            await TransferLine.create(
                transfer=transfer,
                transfer_plan=self.transfer_plan,
                product_variant=self.product_variant,
                planned_qty=await self.qty_from_product_uom(extra.quantity),
                uom=self.uom,
                lot=extra.lot or lot,
                owner=self.owner,
                description=self.description,
                packaging=self.packaging_id,
                # `packs_for` measures against the pack's own size, which is in the
                # product's unit — the reservation quantity already is, so it is passed
                # straight through (the same figure TransferPlan.explode hands it).
                packaging_qty=await self.packs_for(extra.quantity),
                source_location=extra.location,
                dest_location=self.dest_location,
                reservation=extra,
            )
        await self._refresh_transfer_availability(transfer)

    def _draws_from_stock(self, transfer):
        """Does this line take goods off one of OUR shelves?

        A different question from `_holds_reserved_stock`, which asks whether it holds a
        CLAIM on them — and the two disagree exactly where it matters. A "To Order" plan and
        a `None`-policy transfer type both reserve nothing and still pick from the
        warehouse, so the lot on such a line is as much a choice of which stock leaves as on
        any other pick, and is scoped by what is actually there.

        Only goods that are not on our shelves at all have no availability to be scoped by:
        a receipt, where the lot does not exist yet and is named rather than chosen, and a
        return, whose source is the counterparty's location.
        """
        return not (transfer.is_return or transfer.transfer_type.move_type == "Receipt")

    def _holds_reserved_stock(self, transfer):
        """Does a line on this transfer hold a claim on stock at all?

        Receipts bring stock in and returns come from the customer's location — neither
        reserves — and a "None" policy transfer deliberately reserves nothing. On those,
        `planned_qty` is the quantity to handle, not stock held, so nothing here may touch it.

        A DEDICATED ("To Order") plan is deliberately NOT excluded here, though its
        automatic paths do exclude it (`_explode_plans`, `reserve_available_stock`). The
        difference is who is asking: those run on their own and must not help themselves to
        free stock the order will not use. This predicate gates a MANUAL act — a person
        choosing a lot, or splitting a line by hand — and an allocation nobody holds can be
        taken by another document before the pick. Excluding dedicated plans here left a
        To-Order line unable to be reserved by any route at all, since the automatic ones
        already declined it.
        """
        return not (
            transfer.is_return
            or transfer.transfer_type.move_type == "Receipt"
            or (transfer.transfer_type.reservation_policy or "Strict") == "None"
        )

    async def _reservation_target_qty(self, held):
        """How much this line should hold once its lot is applied.

        Whatever it already holds carries over to the new lot. With nothing held (the lot was
        cleared and saved, or the line is still Waiting) it owes its plan's still-unreserved
        demand — which already nets off whatever sibling lines hold.

        Shared with the on-screen effect so the figure a user sees before saving is the one
        the save acts on, rather than a second guess that can drift from it.
        """
        if held:
            # A reservation is in the variant's UoM; this figure is in the line's.
            return await self.qty_from_product_uom(held.quantity)
        target = self.planned_qty
        if target <= 0:
            await self.fetch_related("transfer_plan")
            if self.transfer_plan:
                await self.transfer_plan.compute_line_totals()
                target = self.transfer_plan.unreserved_quantity
        return target

    async def give_up_held(self, quantity):
        """Let go of up to `quantity` (the variant's UoM) of what this line holds, because
        the stock behind it is gone — scrapped as damaged. Returns how much was let go.

        The line keeps what still stands. Units it can no longer hold become a row of their
        own with nothing behind it, as Split Line and Reserve Stock shape them, so the rows
        still add up to the demand and Reserve Stock can find replacements for exactly
        those. A hold given up whole leaves the row in place holding nothing, as Unreserve
        does. Recorded picks stay as they were: whether the broken unit was one of them is
        the picker's to say.
        """
        await self.fetch_related("reservation", "transfer")
        held = self.reservation
        if not held or held.state not in ("Reserved", "Partially Consumed"):
            return 0.0
        give = min(quantity, held.quantity - held.quantity_consumed)
        if give <= 1e-9:
            return 0.0
        if is_zero(held.quantity - held.quantity_consumed - give, digits=6):
            await held.release()
            # The lot named the stock that hold secured. It goes with the claim unless a
            # pick was recorded against it — a tracked line with a done quantity names one.
            vals = {"reservation": None}
            if not self.done_qty:
                vals["lot"] = None
            await self.update(**vals)
            return give

        TransferLine = get_model("TransferLine")
        keep = held.quantity - give
        # Reservation bookkeeping is elevated wherever it happens (see StockReservation).
        with elevate():
            await held.update(quantity=keep)
        lost = await self.qty_from_product_uom(give)
        vals = {"planned_qty": await self.qty_from_product_uom(keep)}
        if self.packaging_id:
            vals["packaging_qty"] = await self.packs_for(keep)
        await self.update(**vals)
        await TransferLine.create(
            transfer=self.transfer_id,
            transfer_plan=self.transfer_plan_id,
            product_variant=self.product_variant_id,
            planned_qty=lost,
            uom=self.uom_id,
            owner=self.owner_id,
            description=self.description,
            packaging=self.packaging_id,
            packaging_qty=await self.packs_for(give),
            source_location=self.source_location_id,
            dest_location=self.dest_location_id,
        )
        return give

    async def _refresh_transfer_availability(self, transfer):
        """Re-derive the parent transfer's Ready/Waiting state after its reservations moved.

        Only while it is still Waiting/Ready: once picking has started the state reflects
        recorded work, not availability, and rewriting it would demote a transfer whose other
        lines are already being handled.
        """
        if transfer.state not in ["Waiting", "Ready"]:
            return
        await transfer._check_availability()
        await transfer.save()

    async def _maybe_start_transfers(cls, lines):
        """Flip each affected parent transfer to In Progress the first time one
        of its lines carries a picked quantity. Guarded to Waiting/Ready inside
        Transfer._mark_started, so it's a no-op once already started/done."""
        seen = set()
        for line in lines:
            if (line.done_qty) <= 0:
                continue
            await line.fetch_related("transfer")
            transfer = line.transfer
            if not transfer or transfer.id in seen:
                continue
            seen.add(transfer.id)
            await transfer._mark_started()

    def pick_quantity(self, transfer):
        """How much ticking this line as picked records: its planned quantity, or 0 when
        there is nothing it may move yet.

        On a transfer that reserves stock, a line whose stock is not held is demand still
        waiting, not a pick: filling it in would ship goods that are not there, and it
        would fail at the move. Everywhere else (a receipt, a return, a type reserving
        nothing) every line is the pick list. Mark All Done fills lines by the same rule.
        """
        if self._holds_reserved_stock(transfer) and not self.reservation_id:
            return 0.0
        return self.planned_qty

    @Model.calculate("done_qty", "planned_qty", "reservation", "transfer")
    async def compute_picked(self):
        await self.fetch_related("transfer__transfer_type")
        for record in self:
            transfer = record.transfer
            target = record.pick_quantity(transfer) if transfer and transfer.transfer_type else 0.0
            record.can_pick = target > 0
            record.picked = target > 0 and record.done_qty + 1e-9 >= target

    async def set_picked(self):
        """Ticking fills Qty Done with the pick quantity; clearing the tick empties it.

        Clearing empties only a line that WAS picked in full: a short pick (3 of 5) is not
        ticked, so a stray "not picked" must not wipe the quantity someone typed.
        """
        await self.fetch_related("transfer__transfer_type")
        for record in self:
            target = record.pick_quantity(record.transfer)
            if record.picked:
                if target <= 0:
                    raise UserError(t("This line has no stock reserved yet, so there is nothing to pick."))
                record.done_qty = target
            elif record.done_qty + 1e-9 >= target > 0:
                record.done_qty = 0.0

    @Model.calculate("planned_qty", "done_qty")
    async def compute_remaining_qty(self):
        for record in self:
            record.remaining_qty = max(0, record.planned_qty - record.done_qty)

    @Model.calculate("planned_qty", "transfer_plan", "uom")
    async def compute_reservation_status(self):
        """Compute reservation display: 'Available', 'Waiting', or '3 of 10 Units'."""
        for record in self:
            demand = 0
            if record.transfer_plan:
                demand = record.transfer_plan.quantity
            else:
                demand = record.planned_qty

            reserved = record.planned_qty

            if demand <= 0 or reserved >= demand:
                record.reservation_status = "Available"
            elif reserved > 0:
                uom_name = record.uom.name if record.uom else ""
                rounding = record.uom.rounding if record.uom else 0.01
                precision = rounding_to_digits(rounding, default=0)
                r = f"{reserved:.{precision}f}"
                d = f"{demand:.{precision}f}"
                # Strip trailing zeros for clean display
                r = r.rstrip("0").rstrip(".") if "." in r else r
                d = d.rstrip("0").rstrip(".") if "." in d else d
                record.reservation_status = f"{r} of {d} {uom_name}".strip()
            else:
                record.reservation_status = "Waiting"

    @Model.ui_effect("product_variant")
    async def on_product_variant_change(self):
        """A lot or pack of the previous product no longer applies. (The unit follows the
        product through `compute_uom`, on every path.)"""
        self.lot = None
        self.lot_name = None
        self.packaging = None
        self.packaging_qty = 0

    @Model.calculate("product_variant")
    async def compute_uom(self):
        """The product's own unit, unless the caller names one (an editable compute)."""
        await self.fetch_related(
            "product_variant", "product_variant__product", "product_variant__product__uom"
        )
        for line in self:
            variant = line.product_variant
            product = variant.product if variant else None
            line.uom = product.uom if product else None

    @Model.calculate("packaging", "packaging_qty")
    async def compute_planned_qty(self):
        """Packs × pack size, when the line counts in packs. A line without a pack (nearly
        every line) keeps the quantity it was given; a quantity written on its own is never
        recounted from packs — only a change of pack or pack count derives it again."""
        await self.fetch_related("packaging")
        for line in self:
            if line.packaging and line.packaging_qty:
                line.planned_qty = (line.packaging.qty or 1) * line.packaging_qty
            else:
                line.planned_qty = line.planned_qty

    @Model.calculate("tracking")
    async def compute_can_split(self):
        """Is there anything a split could say about this row?

        Serial goods are already one line per unit — `TransferPlan.explode` made them that
        way — so there is no quantity left to divide, whatever else is configured.

        Otherwise a split needs a REASON, meaning something the parts can differ by:
          * lots, when the product is lot-tracked and lots are switched on — take 3 from one
            batch and 2 from another, which one lot cell cannot say; or
          * destinations, when there is more than one location to put stock away into —
            sixty received, forty to one bin and twenty to another.

        With neither, two halves of a row are the row it started as, written twice.
        """
        Configuration = get_model("Configuration")
        # Read the settings ONCE for the whole page, not per row — this fills a column on
        # every render of the grid.
        multi_locations = bool(await Configuration.get_config("inventory_use_multi_locations"))
        use_lots = bool(await Configuration.get_config("inventory_use_lots"))
        for record in self:
            if record.tracking == "Serial":
                record.can_split = False
            elif record.tracking == "Lot" and use_lots:
                record.can_split = True
            else:
                record.can_split = multi_locations

    @Model.calculate("reservation", "uom", "product_variant", "planned_qty", "transfer")
    async def compute_reserved_qty(self):
        # The declared relations are loaded for the whole page already; the transfer's type is
        # one more level, fetched once for the page rather than a query per row. It says
        # whether reservation is part of this document's story at all; asking
        # `_holds_reserved_stock` per row would be the precise answer and a query each.
        await self.fetch_related("transfer__transfer_type")
        for record in self:
            reservation = record.reservation
            if not reservation or reservation.state not in ("Reserved", "Partially Consumed"):
                record.reserved_qty = 0.0
            else:
                # A reservation is denominated in the variant's UoM and the line is labelled
                # with its own, so a Dozen line would otherwise report twelve times its hold.
                record.reserved_qty = await record.qty_from_product_uom(reservation.quantity)

            planned = record.planned_qty
            unit = record.uom.name if record.uom else ""
            transfer = record.transfer
            move_type = transfer.transfer_type.move_type if transfer and transfer.transfer_type else None
            if transfer and (transfer.is_return or move_type == "Receipt"):
                # Nothing is ever held on these, so a ratio would report an absence that is
                # not a shortfall. The quantity alone is the whole answer.
                record.reserved_summary = f"{planned:g} {unit}".strip()
                record.reserved_color = ""
            else:
                record.reserved_summary = f"{record.reserved_qty:g}/{planned:g} {unit}".strip()
                if record.reserved_qty <= 0:
                    record.reserved_color = "red"
                elif record.reserved_qty + 1e-9 < planned:
                    record.reserved_color = "orange"
                else:
                    record.reserved_color = "green"

    @Model.ui_effect("lot")
    async def on_lot_change(self):
        """Keep the reserved figure in step with the picker, before anything is saved.

        The figure has to move both ways or it lies either way round: left alone on clear the
        row claims "2 reserved" against no lot, and left at 0 when a lot goes back in it claims
        the line will pick nothing. So it mirrors what the save will do — nothing held with no
        lot, and with a lot the quantity the save will take (capped by what that lot can
        actually give, when the line is starting from nothing).

        Untouched on transfers whose lines hold no claim: there `planned_qty` is the quantity
        to handle, and it is not this field's to rewrite.
        """
        await self.fetch_related("transfer", "reservation", "product_variant", "source_location", "lot")
        transfer = self.transfer
        if not transfer:
            return
        await transfer.fetch_related("transfer_type", "source_location")
        if not self._holds_reserved_stock(transfer):
            return

        reservation = self.reservation
        held = reservation if (reservation and reservation.state == "Reserved") else None
        if not self.lot:
            # Only a line actually holding stock gives a figure up; one already holding
            # nothing keeps whatever it is planned to pick.
            if held:
                self.planned_qty = 0
            return

        target_qty = await self._reservation_target_qty(held)
        if held:
            # The save moves this exact amount onto the chosen lot, or refuses outright.
            self.planned_qty = target_qty
            return

        # Starting from nothing, the save takes what the lot can spare — so show that, not an
        # optimistic figure the save would then quietly cut down.
        location = self.source_location or transfer.source_location
        if not location:
            return
        available = await get_model("StockReservation").get_available_quantity(
            self.product_variant, location, self.lot
        )
        self.planned_qty = min(target_qty, available or 0)

    @Model.validate("planned_qty", "done_qty")
    async def validate_quantities(self):
        if self.planned_qty < 0:
            raise UserError("Planned quantity cannot be negative.")
        if self.done_qty < 0:
            raise UserError("Done quantity cannot be negative.")
        if (self.done_qty) > (self.planned_qty):
            raise UserError(
                t(
                    "Done quantity ({done_qty}) cannot exceed planned quantity ({planned_qty}).",
                    done_qty=self.done_qty,
                    planned_qty=self.planned_qty,
                )
            )

    @Model.validate("lot", "lot_name", "product_variant", "done_qty", "planned_qty")
    async def validate_lot_tracking(self):
        """Validate lot requirements based on product tracking setting.

        For serial-tracked products, validates quantity at creation time
        (not just at validation) to prevent invalid transfer lines from
        being created in the first place.

        Accepts either lot (M2O) or lot_name (text) as valid assignment.
        lot_name is resolved to a Lot record during transfer validation.
        """
        if not self.product_variant:
            return

        await self.fetch_related("product_variant")
        await self.product_variant.fetch_related("product")
        product = self.product_variant.product

        if not product:
            return

        # An untracked product has no lot to carry. `_resolve_lot_names` skips it, so a
        # name entered here used to be discarded at validation without a word — the
        # operator typed a batch number, saved, and it was simply gone. Say so instead.
        if product.tracking == "None" and (self.lot or self.lot_name):
            raise UserError(
                t(
                    "Product '{variant}' is not lot or serial tracked, so it cannot carry "
                    "a lot number. Enable tracking on the product, or clear the entry.",
                    variant=self.product_variant.name,
                )
            )

        # Only validate lot requirements when done_qty > 0 (actual processing)
        if self.done_qty and self.done_qty > 0:
            has_lot = bool(self.lot) or bool(self.lot_name)

            if product.tracking == "Lot":
                if not has_lot:
                    raise UserError(
                        t(
                            "Product '{variant}' requires lot tracking. Please specify a lot number.",
                            variant=self.product_variant.name,
                        )
                    )
            elif product.tracking == "Serial":
                if not has_lot:
                    raise UserError(
                        t(
                            "Product '{variant}' requires serial number tracking. "
                            "Please specify a serial number.",
                            variant=self.product_variant.name,
                        )
                    )
                if self.done_qty != 1:
                    raise UserError(
                        t(
                            "Product '{variant}' uses serial number tracking. "
                            "Each line must have a quantity of 1.",
                            variant=self.product_variant.name,
                        )
                    )

    @Model.validate("lot", "product_variant")
    async def validate_lot_product_match(self):
        """Ensure lot belongs to the same product."""
        if self.lot and self.product_variant:
            await self.fetch_related("lot", "product_variant")
            await self.product_variant.fetch_related("product")
            await self.lot.fetch_related("product")

            if self.lot.product.id != self.product_variant.product.id:
                raise UserError(t("Lot '{lot}' belongs to a different product.", lot=self.lot.name))

    @Model.validate("packaging", "product_variant")
    async def validate_packaging_product_match(self):
        """Ensure packaging belongs to the same product."""
        if self.packaging and self.product_variant:
            await self.fetch_related("packaging", "product_variant")
            await self.product_variant.fetch_related("product")
            await self.packaging.fetch_related("product")

            if self.packaging.product.id != self.product_variant.product.id:
                raise UserError(t("Packaging '{packaging}' belongs to a different product.", packaging=self.packaging.name))

    @Model.validate("uom", "product_variant")
    async def validate_uom_category(self):
        """Ensure selected UoM is compatible with product's UoM (same category)."""
        if not self.uom or not self.product_variant:
            return

        await self.fetch_related("uom", "product_variant")
        await self.product_variant.fetch_related("product")
        product = self.product_variant.product

        if not product:
            return

        await product.fetch_related("uom")
        product_uom = product.uom

        if not product_uom:
            return

        # Check if UoMs are compatible (same category)
        if not await self.uom.is_compatible(product_uom):
            await self.uom.fetch_related("category")
            await product_uom.fetch_related("category")
            uom_cat = self.uom.category.name if self.uom.category else "No Category"
            product_cat = product_uom.category.name if product_uom.category else "No Category"
            raise UserError(
                t(
                    "UoM '{uom}' ({uom_cat}) is not compatible with "
                    "product UoM '{product_uom}' ({product_cat}). "
                    "Please select a UoM from the same category.",
                    uom=self.uom.name,
                    uom_cat=uom_cat,
                    product_uom=product_uom.name,
                    product_cat=product_cat,
                )
            )

    async def get_qty_in_product_uom(self, qty: float = None) -> float:
        """Convert a quantity from line's UoM to product's base UoM.

        Args:
            qty: Quantity to convert (defaults to done_qty)

        Returns:
            Quantity in product's base UoM
        """
        if qty is None:
            qty = self.done_qty

        if qty == 0:
            return 0

        await self.fetch_related("uom", "product_variant")
        if not self.uom or not self.product_variant:
            return qty

        await self.product_variant.fetch_related("product")
        product = self.product_variant.product
        if not product:
            return qty

        await product.fetch_related("uom")
        product_uom = product.uom
        if not product_uom:
            return qty

        # Same UoM - no conversion needed
        if self.uom.id == product_uom.id:
            return qty

        # Convert from line UoM to product UoM
        return await self.product_variant.to_stock_uom(qty, self.uom)

    async def qty_from_product_uom(self, qty: float) -> float:
        """Convert a stock-UoM quantity into this line's own UoM.

        The inverse of `get_qty_in_product_uom`. Needed whenever a reservation's
        quantity becomes this line's `planned_qty`: reservations are denominated in the
        variant's UoM and the line is labelled with its own, so handing one straight to
        the other understates a Dozen line by a factor of twelve. See the UoM boundary
        note on TransferPlan.
        """
        if not qty:
            return qty or 0

        await self.fetch_related("uom", "product_variant")
        if not self.uom or not self.product_variant:
            return qty
        return await self.product_variant.from_stock_uom(qty, self.uom)

    async def action_split_line(self):
        """Open the split wizard — divide this line into parts, one lot or serial each.

        Reservation splits a line when the stock it found sat in more than one BIN; nothing
        splits one by LOT, and the grid refuses hand-added rows because every row on it
        backs a real reservation. This is the door.
        """
        await self.fetch_related("transfer", "product_variant")
        transfer = self.transfer
        if transfer.state in ("Draft", "Done", "Cancelled"):
            raise UserError(
                t(
                    "'{transfer}' is {state} — a line can only be split while the transfer "
                    "is being worked on.",
                    transfer=transfer.name,
                    state=transfer.state,
                )
            )
        await self.product_variant.fetch_related("product")
        product = self.product_variant.product
        if product and product.tracking == "Serial":
            # A serial IS one unit, so explosion already produced one line per unit and
            # there is no quantity here to divide. The button hides on these rows; this
            # covers the method being reached any other way.
            from .transfer_line_split_wizard import serial_line_message

            raise UserError(serial_line_message(product))
        return {
            "type": "wizard",
            "model": "TransferLineSplitWizard",
            "title": t("Split Line"),
            "ctx": {"default_line": self.id, "active_id": self.id},
        }

    async def split_serials(self, lots):
        """
        Split a serial-tracked line into one line per lot/serial.
        Creates new lines and deletes the current line.
        """
        if not lots:
            return []

        await self.fetch_related("product_variant", "transfer")
        if not self.product_variant:
            raise UserError("Product variant is required to split serials.")

        await self.product_variant.fetch_related("product")
        product = self.product_variant.product
        if not product or product.tracking != "Serial":
            raise UserError("Serial split is only allowed for serial-tracked products.")

        TransferLine = get_model("TransferLine")
        created = []

        for lot in lots:
            created.append(
                await TransferLine.create(
                    transfer=self.transfer,
                    product_variant=self.product_variant,
                    planned_qty=1,
                    done_qty=1,
                    lot=lot,
                    uom=self.uom,
                    description=self.description,
                    packaging=self.packaging_id,
                    packaging_qty=await self.packs_for(1),
                    source_location=self.source_location,
                    dest_location=self.dest_location,
                )
            )

        await self.delete()
        return created
