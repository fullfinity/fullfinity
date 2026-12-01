# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import compare, is_zero


def serial_line_message(product):
    """Why a serial line has nothing to divide — said once, for both the door and the wizard.

    Serial goods already arrive one line per unit (`TransferPlan.explode`), so there is no
    quantity left to divide. Every other product can be split, tracked or not: a lot is only
    the most common reason two parts of one line differ, not the only one — untracked goods
    are split to put away into two bins, or to get half a line into a box.
    """
    return t(
        "'{product}' is serial tracked, so each line is already one unit. Name the serial "
        "on the line itself rather than splitting it.",
        product=product.name if product else "",
    )


class TransferLineSplitWizard(Model):
    """Divide one operation line into several, each carrying its own lot or serial.

    Reservation already splits a line when the stock it found sat in more than one source
    bin. Nothing else does, so a line that needs to become two for any other reason had no
    way to be recorded — the grid refuses hand-added rows because every row on it backs a
    real reservation. A lot is the commonest reason (draw 3 from one batch and 2 from
    another, which one lot cell cannot say), but not the only one: an untracked receipt is
    split to put away into two bins, and any line is split to get part of it into a box.

    Two shapes, chosen by the transfer, not by the user:

    * A pick that HOLDS STOCK (delivery, internal, dropship) allocates: every part names a
      lot that has to be there, and confirming re-points the reservations. The parts are
      checked against what is actually free — including whatever this line already holds,
      which is the stock the split is dividing up — before anything is released.
    * A transfer that holds none (a receipt, a return, a `None` reservation policy) merely
      LABELS: the lots do not exist in stock yet, so the parts carry names to be resolved
      when the goods are validated in. Availability says nothing here and is not consulted.

    The parts must add up to the line exactly. A split that quietly changed the quantity
    would be an edit to the demand wearing a split's clothes — receiving or shipping less
    than was asked for is `done_qty` and a backorder, which is a different decision made on
    a different screen.

    Serial-tracked goods never get here: a serial IS one unit, so `TransferPlan.explode`
    already produces one line per unit and there is nothing left to divide. Splitting one
    is refused at the door rather than left to fail the arithmetic with a message about
    quantities, which would not explain why.
    """

    _transient = True
    _verbose_name = "Split Line"

    line = ManyToOne(
        "TransferLine",
        related_name="split_wizards",
        required=True,
        on_delete="CASCADE",
        description="Line",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="transfer_line_split_wizards",
        related_field="line__product_variant",
        store=False,
        on_delete="CASCADE",
        description="Product",
    )
    product = ManyToOne(
        "Product",
        related_name="transfer_line_split_wizards",
        related_field="line__product_variant__product",
        store=False,
        on_delete="CASCADE",
        description="Product Template",
    )
    uom = ManyToOne(
        "UoM",
        related_name="transfer_line_split_wizards",
        related_field="line__uom",
        store=False,
        on_delete="SET NULL",
        description="Unit",
    )
    total_qty = Float(
        default=0.0,
        precision="uom__rounding",
        suffix_field="uom",
        readonly=True,
        description="Quantity to Split",
    )
    allocated_qty = Float(
        default=0.0,
        precision="uom__rounding",
        suffix_field="uom",
        readonly=True,
        calculate="compute_allocation",
        store=False,
        description="Allocated",
    )
    unallocated_qty = Float(
        default=0.0,
        precision="uom__rounding",
        suffix_field="uom",
        readonly=True,
        calculate="compute_allocation",
        store=False,
        description="Left to Allocate",
        hint="Must reach zero — the parts of a split add up to the line they came from.",
    )
    # Which of the two shapes this wizard is in. Resolved once at open time from the
    # transfer, because the answer is a property of the document and the same for every
    # row: a per-row rule would only re-derive it, and the grid needs it to decide which
    # cell it even offers.
    # Two different questions, and conflating them is what left a "To Order" delivery's lot
    # cell unscoped: `picks_stock` asks whether the goods come off OUR shelf (so the part
    # chooses a lot that is there), `reserves_stock` asks whether the line holds a CLAIM on
    # them (so the split has reservations to move). A `None`-policy or dedicated line is the
    # first without being the second.
    picks_stock = Boolean(
        default=False,
        description="Picks From Stock",
        hint="The goods come off our own shelf, so each part chooses a lot that is there.",
    )
    reserves_stock = Boolean(
        default=False,
        description="Allocates Stock",
        hint="The line holds a reservation, so the split has claims to move onto the parts.",
    )
    # What the split is FOR, in this row's own terms. A fixed sentence could not be right
    # for every case: it read "give each part its own lot or serial" over an untracked
    # product, which names the one thing that row cannot be divided by, and it never
    # mentioned the destination — the reason an untracked line is split at all.
    intro = Char(
        max_length=255,
        readonly=True,
        calculate="compute_intro",
        store=False,
        description="Intro",
    )
    tracked = Boolean(
        default=False,
        description="Lot Tracked",
        hint="Lot-tracked goods give each part its own lot; untracked ones are divided by "
        "quantity and destination alone.",
    )
    lines = OneToMany(
        "TransferLineSplitWizardLine",
        related_name="wizard",
        description="Parts",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        """Open on the line's own quantity, pre-split as far as the goods allow."""
        defaults = await super()._default_get(context)
        context = context or {}

        line_id = context.get("active_id") or context.get("default_line")
        if not line_id:
            return defaults

        TransferLine = get_model("TransferLine")
        line = await TransferLine.filter(id=line_id).first()
        if not line:
            return defaults
        await line.fetch_related("transfer", "product_variant", "uom", "lot", "dest_location")
        transfer = line.transfer
        if not transfer or not line.product_variant:
            return defaults
        await transfer.fetch_related("transfer_type")
        await line.product_variant.fetch_related("product")
        product = line.product_variant.product
        tracking = (product.tracking or "None") if product else "None"

        defaults["line"] = line
        defaults["product_variant"] = line.product_variant
        defaults["product"] = product
        defaults["uom"] = line.uom
        defaults["total_qty"] = line.planned_qty
        defaults["picks_stock"] = line._draws_from_stock(transfer)
        defaults["reserves_stock"] = line._holds_reserved_stock(transfer)
        defaults["tracked"] = tracking == "Lot"

        Line = get_model("TransferLineSplitWizardLine")
        # ONE row, carrying the line exactly as it stands. Adding a part is the user's move —
        # "Add an item" is right there — and it is the move they are here to make.
        #
        # It used to open with a second, empty row as a hint about what to do next. That is a
        # guess presented as data: a 0-unit part is not a thing anyone wants, it fails the
        # arithmetic check the moment they press Split, and on a wizard that also asks for a
        # lot and a destination it is a row of blanks to be filled or deleted before the
        # dialog will close. Splitting an even quantity in half would have been a different
        # guess, wrong on every odd one.
        rows = [
            await Line.new(
                cls._row_vals(line, product, quantity=line.planned_qty, lot=line.lot),
                init_mode=False,
                _skip_defaults=True,
            ),
        ]

        defaults["lines"] = rows
        return defaults

    def _row_vals(cls, line, product, quantity, lot):
        # Records, not ids: a transient row is serialized straight to the client, so a
        # by-id reference would leave the lot cell with no name to render.
        return {
            "lot": lot,
            "lot_name": None,
            "quantity": quantity,
            # Where this part goes. Seeded from the line so an untouched part lands exactly
            # where the whole line would have — splitting a receipt to put half of it in
            # another bin is the reason an untracked line is ever split at all.
            "dest_location": line.dest_location,
            "product": product,
            "uom": line.uom,
            "pick_line": line,
        }

    @Model.calculate("lines", "lines__quantity", "total_qty")
    async def compute_allocation(self):
        for record in self:
            allocated = sum(row.quantity for row in (record.lines or []))
            record.allocated_qty = allocated
            record.unallocated_qty = record.total_qty - allocated

    @Model.calculate("tracked", "picks_stock", "line")
    async def compute_intro(self):
        Configuration = get_model("Configuration")
        multi_locations = bool(await Configuration.get_config("inventory_use_multi_locations"))
        for record in self:
            reasons = []
            if record.tracked:
                # "lot or serial" only where a serial is possible; a Lot-tracked product
                # never has one, and naming it invites a number that does not exist.
                reasons.append(t("its own lot") if record.picks_stock else t("its own lot number"))
            if multi_locations:
                reasons.append(t("its own destination"))
            if not reasons:
                record.intro = t(
                    "Divide this line into parts you can handle separately. The parts add up "
                    "to the line — to move less than was asked for, record what was handled "
                    "and take a backorder."
                )
                continue
            record.intro = t(
                "Give each part {reasons}. The parts add up to the line — to move less than "
                "was asked for, record what was handled and take a backorder.",
                reasons=t(" or ").join(reasons),
            )

    async def action_split(self):
        """Divide the line into its parts, moving the reservations with them."""
        await self.fetch_related("line", "lines", "product_variant")

        line = self.line
        if not line:
            raise UserError(t("No line to split."))
        await line.fetch_related(
            "transfer", "transfer_plan", "product_variant", "uom", "lot", "reservation",
            "source_location", "dest_location", "owner",
        )
        transfer = line.transfer
        await transfer.fetch_related("transfer_type", "source_location")
        if transfer.state in ("Draft", "Done", "Cancelled"):
            raise UserError(
                t(
                    "'{transfer}' is {state} — a line can only be split while the transfer "
                    "is being worked on.",
                    transfer=transfer.name,
                    state=transfer.state,
                )
            )

        await line.product_variant.fetch_related("product", "product__uom")
        product = line.product_variant.product
        tracking = (product.tracking or "None") if product else "None"
        if tracking == "Serial":
            raise UserError(serial_line_message(product))
        tracked = tracking == "Lot"
        await line.fetch_related("uom")
        rounding = line.uom.rounding if line.uom else (product.uom.rounding if product and product.uom else None)

        parts = [row for row in (self.lines or []) if not is_zero(row.quantity)]
        if len(parts) < 2:
            raise UserError(
                t("Give the split at least two parts with a quantity — one part is the line you already have.")
            )
        for row in parts:
            if (row.quantity) < 0:
                raise UserError(t("A part cannot be a negative quantity."))

        total = sum(row.quantity for row in parts)
        if compare(total, line.planned_qty, rounding=rounding) != 0:
            raise UserError(
                t(
                    "The parts add up to {total} but the line is {line}. A split divides the "
                    "line — to move less than was asked for, record it as done and take a backorder.",
                    total=f"{total:g}",
                    line=f"{(line.planned_qty):g}",
                )
            )

        picks = line._draws_from_stock(transfer)
        reserves = line._holds_reserved_stock(transfer)
        if picks:
            await self._check_allocation(line, transfer, parts, tracked)
        elif tracked:
            # Nothing is allocated, so a part may still be unnamed — the goods have not
            # arrived and the numbers are read off the cartons at validation. Only a
            # duplicate is refused, because two parts of one line under one lot name is
            # not a split, it is the line it started as.
            self._check_distinct(parts, "lot_name")
        self._check_distinct(parts, "lot")

        held = line.reservation if line.reservation and line.reservation.state == "Reserved" else None
        if line.reservation and line.reservation.state == "Partially Consumed":
            raise UserError(
                t(
                    "'{transfer}' is already being picked from this line ({done} of {qty} handled). "
                    "Finish or cancel that pick before splitting it.",
                    transfer=transfer.name,
                    done=f"{(line.reservation.quantity_consumed):g}",
                    qty=f"{(line.reservation.quantity):g}",
                )
            )

        # What has already been handled is divided the same way the demand is, in order:
        # each part is filled to its own share until the recorded quantity runs out. It has
        # to go somewhere — leaving it all on the first part would report units picked from
        # a lot that only holds a fraction of them.
        remaining_done = line.done_qty
        shares = []
        for row in parts:
            share = min(remaining_done, row.quantity)
            shares.append(share)
            remaining_done -= share

        # The old claim goes first. Reserving the parts while it still stands would fail
        # against this line's own hold — that stock IS what the split is dividing up — and
        # the allocation check above has already established every part can be covered.
        if held:
            await held.release()

        TransferLine = get_model("TransferLine")
        first, rest = parts[0], parts[1:]

        # The first part keeps the original row, so the line's identity (and anything
        # pointing at it) survives a split rather than being replaced by strangers.
        await line.update(
            reservation=None,
            planned_qty=first.quantity,
            done_qty=0,
            lot_name=first.lot_name,
            dest_location=first.dest_location or line.dest_location,
        )
        created = [line]
        for row in rest:
            created.append(
                await TransferLine.create(
                    transfer=transfer,
                    transfer_plan=line.transfer_plan,
                    product_variant=line.product_variant,
                    planned_qty=row.quantity,
                    uom=line.uom,
                    lot_name=row.lot_name,
                    owner=line.owner,
                    description=line.description,
                    packaging=line.packaging_id,
                    packaging_qty=await line.packs_for(row.quantity),
                    source_location=line.source_location,
                    dest_location=row.dest_location or line.dest_location,
                )
            )

        if reserves:
            created = await self._reserve_parts(line, transfer, created, parts, rounding)
        else:
            # Nothing to allocate, so the lot (where there is one) is a plain label.
            for record, row in zip(created, parts):
                if row.lot:
                    await record.update(lot=row.lot)

        # The handled quantity goes on last of all: a tracked line validates that a
        # `done_qty` above zero names a lot, so a part carrying one before its lot arrived
        # would be refused for a lot it is one write away from having.
        for record, share in zip(created, shares):
            if not is_zero(share):
                await record.update(done_qty=share)

        await line._refresh_transfer_availability(transfer)
        return {
            "type": "notify",
            "color": "green",
            "title": t("Line split"),
            "message": t_plural(
                "'{product}' is now {count} line.",
                "'{product}' is now {count} lines.",
                product=line.product_variant.name,
                count=len(created),
            ),
            "close": True,
            "reload": True,
        }

    def _check_distinct(cls, parts, field):
        """Two parts under one lot are not a split — refuse before anything moves."""
        seen = set()
        for row in parts:
            value = row.lot.id if field == "lot" and row.lot else (row.lot_name if field == "lot_name" else None)
            # Falsy, not just None: an untouched text cell posts back as "", and two blanks
            # are two parts nobody has named yet — which is allowed, and is not a clash.
            if not value:
                continue
            if value in seen:
                label = row.lot.name if field == "lot" else row.lot_name
                raise UserError(
                    t(
                        "'{lot}' is on two parts of this split. Splitting a line means giving "
                        "each part its own lot or serial — combine them into one part instead.",
                        lot=label,
                    )
                )
            seen.add(value)

    async def _check_allocation(self, line, transfer, parts, tracked):
        """Every part must be coverable BEFORE the line's own reservation is let go.

        Availability counts what this line already holds, because that stock is exactly
        what the split is dividing up — measuring against the free pool alone would refuse
        every split of a fully-reserved line, which is most of them. A line that picks
        without reserving (a "To Order" plan, a `None`-policy type) holds nothing, so for it
        this is a plain check against the free pool.
        """
        StockReservation = get_model("StockReservation")

        location = line.source_location or transfer.source_location
        if not location:
            raise UserError(
                t(
                    "Set a source location on '{transfer}' before splitting this line — "
                    "there is nowhere to reserve the parts from.",
                    transfer=transfer.name,
                )
            )

        if tracked:
            for row in parts:
                if not row.lot:
                    raise UserError(
                        t(
                            "Every part of this pick needs a lot — the goods are being taken "
                            "off the shelf, so each part has to say which stock it takes."
                        )
                    )
        else:
            # Untracked goods are one undifferentiated pool at this bin, so there is no
            # per-lot arithmetic to do: the parts add up to the line, and the line's own
            # reservation already proves that much is here.
            return

        # Reading stock to VALIDATE a pick is the same bookkeeping the reservation itself
        # does under `elevate()` — the actor holds no inventory-ledger ACLs.
        with elevate():
            levels, _company = await StockReservation.pickable_stock_levels(
                line.product_variant, location, owner=line.owner
            )
        free = {}
        for level in levels:
            if not level.lot:
                continue
            spare = level.quantity - level.reserved_quantity
            if spare > 0:
                free[level.lot.id] = free.get(level.lot.id, 0.0) + spare
        held = line.reservation if line.reservation and line.reservation.state == "Reserved" else None
        if held:
            await held.fetch_related("lot")
            if held.lot:
                free[held.lot.id] = free.get(held.lot.id, 0.0) + held.quantity

        # In the variant's unit, which is what stock is measured in (see the UoM boundary
        # note on TransferPlan) — a Dozen line weighed against loose units is out by twelve.
        wanted = {}
        for row in parts:
            if not row.lot:
                continue
            wanted[row.lot.id] = wanted.get(row.lot.id, 0.0) + await line.get_qty_in_product_uom(row.quantity)

        await line.fetch_related("source_location")
        for row in parts:
            if not row.lot:
                continue
            needed = wanted.get(row.lot.id, 0.0)
            available = free.get(row.lot.id, 0.0)
            if available < needed and not is_zero(needed - available):
                raise UserError(
                    t(
                        "Lot '{lot}' has only {available} of '{product}' available at "
                        "'{location}' — the split asks for {needed}.",
                        lot=row.lot.name,
                        available=f"{available:g}",
                        product=line.product_variant.name,
                        location=location.complete_name or location.name,
                        needed=f"{needed:g}",
                    )
                )

    async def _reserve_parts(self, line, transfer, created, parts, rounding):
        """Secure each part's own claim on the stock the split just let go of.

        Reserve-then-attach in ONE write per part — `reservation` and `lot` land together,
        so the line's own lot sync sees them already in agreement and leaves the claim
        alone. That is the same shape `Transfer.reserve_available_stock` uses to fill a
        line, and it is the only one that works for untracked goods: there, a part carries
        no lot at all, so nothing would trigger a lot-driven reservation.

        A part whose stock turns out to span more than one bin gets a line per bin, exactly
        as an ordinary reservation does — the split does not flatten what reservation would
        otherwise have shown.

        Returns every line the split ended up with, the extra bins included.
        """
        StockReservation = get_model("StockReservation")
        TransferLine = get_model("TransferLine")

        location = line.source_location or transfer.source_location
        rows = []
        for record, row in zip(created, parts):
            reservations = await StockReservation.reserve_stock(
                product_variant=line.product_variant,
                location=location,
                # In the variant's UoM, which is what stock is measured in — see the UoM
                # boundary note on TransferPlan.
                quantity=await line.get_qty_in_product_uom(row.quantity),
                lot=row.lot,
                owner=line.owner,
                origin_model="Transfer",
                origin_id=transfer.id,
                origin_line_model="TransferPlan",
                origin_line_id=line.transfer_plan_id,
                origin_reference=transfer.name,
                allow_partial=True,
                priority=transfer.priority,
            )
            secured = await line.qty_from_product_uom(sum(r.quantity for r in reservations))
            if compare(secured, row.quantity, rounding=rounding) < 0:
                # The books said this was here a moment ago, so something moved underneath
                # the split. Fail the whole thing rather than leave a transfer whose lines
                # quietly hold less than they say.
                raise UserError(
                    t(
                        "Only {secured} of {needed} could be reserved for {part} — nothing "
                        "has been split. Reserve what is available and try again.",
                        secured=f"{secured:g}",
                        needed=f"{row.quantity:g}",
                        part=row.lot.name if row.lot else line.product_variant.name,
                    )
                )

            first = reservations[0]
            await first.fetch_related("location", "lot")
            await record.update(
                planned_qty=await line.qty_from_product_uom(first.quantity),
                lot=first.lot or row.lot,
                source_location=first.location or location,
                reservation=first,
            )
            rows.append(record)
            for extra in reservations[1:]:
                await extra.fetch_related("location", "lot")
                rows.append(
                    await TransferLine.create(
                        transfer=transfer,
                        transfer_plan=line.transfer_plan,
                        product_variant=line.product_variant,
                        planned_qty=await line.qty_from_product_uom(extra.quantity),
                        uom=line.uom,
                        lot=extra.lot or row.lot,
                        owner=line.owner,
                        description=line.description,
                        packaging=line.packaging_id,
                        packaging_qty=await line.packs_for(extra.quantity),
                        source_location=extra.location,
                        dest_location=record.dest_location_id,
                        reservation=extra,
                    )
                )
        return rows

class TransferLineSplitWizardLine(Model):
    """One part of a split — a quantity and the lot or serial it goes to.

    Never persisted. Its `pick_line` carries the line being split, which is what scopes the
    lot picker: on a pick that holds stock the options are the lots with stock in that
    line's own bin (see `Lot.name_search`), and on a receipt they are the whole registry,
    because the goods are not on any shelf yet.
    """

    _transient = True
    _verbose_name = "Split Part"

    wizard = ManyToOne(
        "TransferLineSplitWizard",
        related_name="lines",
        description="Wizard",
        on_delete="CASCADE",
    )
    lot = ManyToOne(
        "Lot",
        related_name="transfer_line_split_wizard_lines",
        description="Lot/Serial",
        on_delete="SET NULL",
        filter="Q(product=product)",
    )
    lot_name = Char(
        max_length=100,
        description="Lot/Serial Name",
        hint="The number printed on the goods. Resolved to a lot record when the transfer is validated.",
    )
    dest_location = ManyToOne(
        "Location",
        related_name="transfer_line_split_wizard_lines",
        description="Destination",
        on_delete="SET NULL",
        hint="Where this part goes. Leave it as it is to send the part where the whole line "
        "was going.",
        filter="Q(location_type__neq='Group')",
    )
    quantity = Float(
        default=0.0,
        precision="uom__rounding",
        suffix_field="uom",
        description="Quantity",
    )
    # Carried on the row so its own cells can key off them without reaching the parent:
    # `product` scopes and seeds the lot picker, `pick_line` scopes it to the stock this
    # pick can actually take, and `uom` gives the quantity its rounding and unit.
    #
    # Computed from the parent rather than defaulted, because a row the user ADDS is built
    # by the client carrying only the parent — without these its lot picker would offer
    # every lot in the database and its quantity would round to the wrong number of places.
    product = ManyToOne(
        "Product",
        related_name="transfer_line_split_wizard_lines",
        description="Product",
        on_delete="CASCADE",
        calculate="compute_row_context",
        store=False,
    )
    pick_line = ManyToOne(
        "TransferLine",
        related_name="split_wizard_lines",
        description="Line",
        on_delete="CASCADE",
        calculate="compute_row_context",
        store=False,
    )
    uom = ManyToOne(
        "UoM",
        related_name="transfer_line_split_wizard_lines",
        description="Unit",
        on_delete="SET NULL",
        calculate="compute_row_context",
        store=False,
    )

    @Model.calculate("wizard")
    async def compute_row_context(self):
        for record in self:
            wizard = record.wizard
            if not wizard:
                record.product = None
                record.pick_line = None
                record.uom = None
                continue
            await wizard.fetch_related("product", "product_variant", "line", "uom")
            # The wizard's `product`/`uom` are read-through, and a parent rebuilt from the
            # client's posted values may arrive without them resolved — so fall back to the
            # records they read through, which are always there.
            product = wizard.product
            if not product and wizard.product_variant:
                await wizard.product_variant.fetch_related("product")
                product = wizard.product_variant.product
            record.product = product
            record.pick_line = wizard.line
            uom = wizard.uom
            if not uom and wizard.line:
                await wizard.line.fetch_related("uom")
                uom = wizard.line.uom
            record.uom = uom
