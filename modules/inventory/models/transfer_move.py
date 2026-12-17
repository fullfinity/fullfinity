# SPDX-License-Identifier: Apache-2.0
from contextvars import ContextVar

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx

# Internal flag: the one sanctioned edit of a recorded move — restating the unit cost of a
# move a back-dated movement re-costed (`restate_unit_cost`).
_move_restate_ctx: ContextVar[bool] = ContextVar("_move_restate_ctx", default=False)


async def get_default_currency_for_move(instance):
    """Get currency from user's company for transfer moves."""
    company = await get_user_company(instance)
    if company:
        await company.fetch_related("currency")
        return company.currency
    return None


class TransferMove(Model):
    """
    Transfer move - immutable record of a stock transaction.

    Like StockLevel and TransferLine, TransferMove is variant-centric:
    product_variant is the primary reference, product is a computed related field.
    """

    _verbose_name = "Transfer Move"
    _name_field = "product_variant"
    _order_by = ["move_date DESC", "id DESC"]

    active = Boolean(default=True, description="Active")

    # Primary reference - the variant (required)
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="transfer_moves",
        required=True,
        description="Product",
        on_delete="CASCADE",
    )

    # Related field to product template (for convenience/filtering)
    product = ManyToOne(
        "Product",
        related_name="transfer_moves",
        description="Product Template",
        on_delete="CASCADE",
        related_field="product_variant__product",
        store=False,
        hint="Product template (computed from variant).",
    )
    # The unit `quantity` is in — always the product's stock unit, because that is what a
    # movement moves (stock levels, cost layers and the ledger all count in it). Derived
    # in `create`, never supplied: a caller converting from its own unit used to pass that
    # unit here too, so 12 units read "12 Dozen".
    uom = ManyToOne(
        "UoM",
        related_name="transfer_moves",
        description="Unit of Measure",
        on_delete="RESTRICT",
    )

    location_from = ManyToOne(
        "Location",
        related_name="moves_from",
        description="Source Location",
        on_delete="CASCADE",
        hint="NULL for receipts (goods coming from outside)",
        filter="Q(location_type__neq='Group')",
    )
    location_to = ManyToOne(
        "Location",
        related_name="moves_to",
        description="Destination Location",
        on_delete="CASCADE",
        hint="NULL for deliveries (goods going outside)",
        filter="Q(location_type__neq='Group')",
    )
    quantity = Float(default=0.0, precision="uom__rounding", description="Quantity", suffix_field="uom")
    # THE answer to "when did this movement happen" — the transfer's effective date, not the
    # moment someone clicked Validate (that is `created_date`). Cost layers are valued at it,
    # journal entries are dated by it, the stock ledger orders by it, and every report keyed
    # on stock dates reads it. A movement entered late therefore lands in its own period, and
    # one dated behind movements already recorded re-costs them (`CostLayer._recost_from`).
    move_date = Datetime(description="Date of Movement", required=True)
    # Whether the cost-pool changes this move made were recorded (`CostPoolChange`), so a
    # back-dated movement can rewind and re-cost it. Every move recorded by this engine is;
    # moves that predate the pool-change ledger are not, and a movement cannot be dated
    # behind one of them — what it drew from the pool is not known, so it cannot be undone.
    pool_tracked = Boolean(default=False, description="Cost Pool Tracked")

    move_type = Selection(
        # Mirrors TransferType.move_type, which has always included "Dropship" — this did
        # not, so validating a dropship transfer failed at the point it recorded its move
        # ("Value 'Dropship' not in allowed choices"). A dropship still moves stock between
        # two virtual locations (Suppliers -> Customers); it just never touches ours, and
        # the ledger has to be able to say so.
        choices=["Receipt", "Delivery", "Internal", "Adjustment", "Scrap", "Dropship"],
        required=True,
        max_length=20,
        description="Move Type",
    )
    transfer = ManyToOne(
        "Transfer",
        related_name="transfer_moves",
        description="Transfer",
        on_delete="SET NULL",
    )

    # Lot tracking
    lot = ManyToOne(
        "Lot",
        related_name="transfer_moves",
        description="Lot/Serial",
        on_delete="RESTRICT",
        hint="Lot or serial number for tracked products",
    )

    owner = ManyToOne(
        "Contact",
        related_name="transfer_moves_owner",
        description="Owner",
        on_delete="SET NULL",
        hint="Owner of the stock for consignment flows",
    )

    # Company and currency
    company = ManyToOne(
        "Company",
        related_name="transfer_moves",
        description="Company",
        default=lambda self: self._default_company(),
        on_delete="SET NULL",
        required=True,
    )
    currency = ManyToOne(
        "Currency",
        related_name="transfer_moves",
        description="Currency",
        default=lambda self: get_default_currency_for_move(self),
        on_delete="RESTRICT",
    )

    # Cost tracking
    unit_cost = Monetary(
        default=0.0,
        description="Unit Cost",
        currency_field="currency",
        hint="Cost per unit at time of move",
    )
    total_cost = Monetary(
        default=0.0,
        description="Total Cost",
        currency_field="currency",
        calculate="compute_total_cost",
        store=True,
    )

    # Origin reference
    origin = Char(max_length=255, description="Source")


    async def _default_company(self):
        """The company this move belongs to, taken from the move itself — never from
        whoever happens to be logged in.

        A move used to default to `get_user_company`, while its parent Transfer derives
        from `warehouse__company`. So a user whose default company is A, moving stock in
        company B's warehouse, produced a transfer belonging to B whose moves belonged to
        A — and CostLayer, StockLedger and LotTraceability all inherited that split, which
        means stock valuation attributed to the wrong legal entity.

        Resolution order, most authoritative first. No single `related_field` can express
        it: `transfer` is optional (adjustments and scrap have none), and a move's
        locations may be customer or vendor locations that belong to no warehouse.
        """
        Location = get_model("Location")

        transfer_id = self.transfer_id
        if transfer_id:
            transfer = await get_model("Transfer").filter(id=transfer_id).skip_calculated_fields().first()
            if transfer and transfer.company_id:
                return transfer.company_id

        # Standalone move (adjustment, scrap): take the company from whichever end of it
        # sits in a warehouse. An inbound move's source is a vendor location and an
        # outbound move's destination is a customer one, so try both.
        for location_id in (self.location_from_id, self.location_to_id):
            if not location_id:
                continue
            location = await Location.filter(id=location_id).skip_calculated_fields().first()
            if location and location.company_id:
                return location.company_id

        return await get_user_company(self)

    async def get_default_currency(self):
        """Get currency from company."""
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            return company.currency
        return None

    @Model.calculate("quantity", "unit_cost")
    async def compute_total_cost(self):
        for record in self:
            record.total_cost = record.quantity * record.unit_cost

    @Model.validate("location_from", "location_to", "move_type")
    async def validate_locations(self):
        """Validate location requirements based on move type."""
        if self.move_type == "Receipt":
            if self.location_from:
                await self.fetch_related("location_from")
                if self.location_from.location_type not in ["Supplier", "Transit"]:
                    raise UserError("Receipt moves should only originate from supplier or transit locations.")
            if not self.location_to:
                raise UserError("Receipt moves must have a destination location.")

        elif self.move_type == "Delivery":
            if not self.location_from:
                raise UserError("Delivery moves must have a source location.")
            if self.location_to:
                await self.fetch_related("location_to")
                if self.location_to.location_type not in ["Customer", "Transit"]:
                    raise UserError("Delivery moves should only go to customer or transit locations.")

        elif self.move_type == "Dropship":
            # Vendor straight to customer: both ends are outside our warehouse, and the
            # move deliberately changes no stock level. Enforce the shape, because a
            # dropship pointing anywhere else would silently record a movement of goods
            # we never held between locations that never saw them.
            if not self.location_from or not self.location_to:
                raise UserError("Dropship moves must have both a source and a destination.")
            await self.fetch_related("location_from", "location_to")
            if self.location_from.location_type != "Supplier":
                raise UserError(
                    "A dropship must start at a supplier location — the vendor ships it."
                )
            if self.location_to.location_type != "Customer":
                raise UserError(
                    "A dropship must end at a customer location — it never reaches our stock."
                )

        elif self.move_type == "Internal":
            if not self.location_from or not self.location_to:
                raise UserError("Internal moves must have both source and destination locations.")

        elif self.move_type == "Adjustment":
            if not self.location_from and not self.location_to:
                raise UserError("Adjustment moves must have a source or destination location.")

        elif self.move_type == "Scrap":
            if not self.location_from:
                raise UserError("Scrap moves must have a source location.")
            if self.location_to:
                await self.fetch_related("location_to")
                if not (self.location_to.is_scrap or self.location_to.location_type == "Disposal"):
                    raise UserError("Scrap destination must be a scrap or disposal location.")

    async def restate_unit_cost(cls, transfer_move, unit_cost):
        """Restate what ``transfer_move`` was valued at — on the move and its stock ledger
        entries — after a back-dated movement re-costed it. Nothing else about a recorded
        move ever changes: not its quantity, its places, nor its date."""
        unit_cost = round(unit_cost, 4)
        if abs(transfer_move.unit_cost - unit_cost) < 1e-6:
            return
        token = _move_restate_ctx.set(True)
        try:
            await cls.update([transfer_move], unit_cost=unit_cost)
        finally:
            _move_restate_ctx.reset(token)
        await get_model("StockLedger").restate_move_cost(transfer_move, unit_cost)

    async def create(cls, records):
        """A movement states its quantity in the product's stock unit, so that is its unit."""
        ids = {
            r["product_variant"] if isinstance(r["product_variant"], int) else r["product_variant"].id
            for r in records if r.get("product_variant")
        }
        units = {}
        if ids:
            for variant in await get_model("ProductVariant").filter(id__in=list(ids)).prefetch_related(
                "product"
            ).include_archived().skip_calculated_fields().all():
                units[variant.id] = variant.product.uom_id if variant.product else None
        for r in records:
            variant = r.get("product_variant")
            if variant is None:
                continue
            vid = variant if isinstance(variant, int) else variant.id
            # DERIVED: the quantity is in stock units whatever unit the caller works in.
            r["uom"] = units.get(vid)
        return await super().create(records)

    async def update(cls, records, **vals):
        """Prevent modifications after creation.

        Transfer moves are immutable audit records. Once created, they
        cannot be modified. Create a new adjustment move to correct errors.
        """
        if _move_restate_ctx.get() and set(vals) <= {"unit_cost", "total_cost"}:
            return await super().update(records, **vals)
        raise UserError("Transfer moves cannot be modified. Create a new adjustment move to correct errors.")

    async def delete(cls, records):
        """Prevent deletion.

        Transfer moves form an immutable audit trail and cannot be deleted.
        """
        raise UserError("Transfer moves cannot be deleted. They form an immutable audit trail.")

    async def locked_through(cls, company):
        """The last day of ``company``'s closed books — a movement dated on or before it is
        refused. The seam, answered None here: inventory alone keeps no books. A module that
        does (`inventory_accounting`) answers from the accounting lock date, so a stock
        movement and the journal entry valuing it are closed by one and the same date.
        """
        return None

    async def assert_datable(cls, move_date, company):
        """Refuse an effective date a movement cannot have — THE one check, run by
        `record` for every movement and by a transfer before it is validated.

        - In the future: a movement is recorded when it has happened. A date ahead of now
          would value stock that is not here yet and date entries in a period not reached.
        - On or before the company's lock date (`locked_through`): the period is closed, and
          a movement there would change stock value the closed books already report. Every
          movement it re-costs is dated after it, so a refused date is the only way a closed
          period could be touched — none of the corrections can be.
        """
        if move_date is None:
            return
        if move_date > utc_now():
            raise UserError(
                t(
                    "A stock movement cannot be dated in the future ({date}). Record it once "
                    "it has happened.",
                    date=readable_datetime(move_date),
                )
            )
        locked = await cls.locked_through(company) if company else None
        if locked and move_date.date() <= locked:
            raise UserError(
                t(
                    "{date} is in a locked period: {company}'s books are locked through "
                    "{lock}. Date the movement after the lock, or ask your accountant to "
                    "move the lock date.",
                    date=readable_date(move_date.date()),
                    company=company.name,
                    lock=readable_date(locked),
                )
            )

    def _stock_effect(cls, move, location_id):
        """Signed change ``move`` made to the stock held at ``location_id`` — the same
        reading `record` applies to the stock levels (a receipt never decrements its
        source, a delivery or scrap never increments its destination, a dropship touches
        neither; an adjustment names one side only)."""
        change = 0.0
        if move.location_from_id == location_id and move.move_type not in ("Receipt", "Dropship"):
            change -= move.quantity
        if move.location_to_id == location_id and move.move_type not in ("Delivery", "Scrap", "Dropship"):
            change += move.quantity
        return change

    async def balance_before(cls, product_variant, location, lot, move_date, move_id=None,
                             unapplied_move_id=None):
        """Physical quantity of ``product_variant`` at ``location`` (``lot`` when given) just
        before a movement dated ``move_date`` — read from the moves, in effective-date order.

        ``move_id`` places a movement already recorded at ``move_date`` (moves at that same
        date with a lower id came first); without it, every move dated on or before
        ``move_date`` counts. Stock present before any move recorded it (an opening balance
        loaded directly) is taken to have been there all along: it is what the current
        level holds beyond what the moves explain. ``unapplied_move_id`` names a move that
        is recorded but has not reached the stock levels yet — it explains none of them.
        """
        base = Q(product_variant=product_variant.id)
        level_filter = {"product_variant": product_variant.id, "location": location.id}
        if lot:
            base &= Q(lot=lot.id)
            level_filter["lot"] = lot.id
        incoming = base & Q(location_to=location.id) & Q(move_type__nin=["Delivery", "Scrap", "Dropship"])
        outgoing = base & Q(location_from=location.id) & Q(move_type__nin=["Receipt", "Dropship"])
        if move_id is None:
            earlier = Q(move_date__lte=move_date)
        else:
            earlier = Q(move_date__lt=move_date) | (Q(move_date=move_date) & Q(id__lt=move_id))

        async def total(q):
            return float(await cls.filter(q).include_archived().sum("quantity") or 0.0)

        with elevate():
            current = float(await get_model("StockLevel").filter(**level_filter).sum("quantity") or 0.0)
            if unapplied_move_id:
                applied = Q(id__neq=unapplied_move_id)
                explained = await total(incoming & applied) - await total(outgoing & applied)
            else:
                explained = await total(incoming) - await total(outgoing)
            before = await total(incoming & earlier) - await total(outgoing & earlier)
        return current - explained + before

    async def _assert_stock_through(cls, product_variant, location, lot, quantity, move_date):
        """Refuse a back-dated issue that would have taken ``location`` below zero at its
        own date or at any movement recorded after it.

        Only a BACK-dated issue needs it — for one dated now, the stock level is the answer
        and `StockLevel.update_quantity` already enforces it. Virtual locations may go
        negative (the same carve-out the stock level makes).
        """
        if location.location_type not in ("Storage", "Group"):
            return
        location_id = location.id
        base = Q(product_variant=product_variant.id) & (Q(location_from=location_id) | Q(location_to=location_id))
        if lot:
            base &= Q(lot=lot.id)
        with elevate():
            later = await cls.filter(base & Q(move_date__gt=move_date)).order_by("move_date ASC", "id ASC").all()
        if not later:
            return
        running = await cls.balance_before(product_variant, location, lot, move_date) - quantity
        low, low_date = running, move_date
        for move in later:
            running += cls._stock_effect(move, location_id)
            if running < low:
                low, low_date = running, move.move_date
        if low < -1e-6:
            await product_variant.fetch_related("product")
            raise UserError(
                t(
                    "Dating this movement {date} would leave {product} at {location} short by "
                    "{short} on {when} — the stock it takes had not arrived yet, or was taken by "
                    "a later movement. Date it later, or allow negative stock on the product.",
                    date=readable_date(move_date.date()),
                    product=product_variant.display_name or product_variant.product.name,
                    location=location.complete_name or location.name,
                    short=f"{-low:g}",
                    when=readable_date(low_date.date()),
                )
            )

    async def record(
        cls,
        product_variant,
        quantity,
        source_location=None,
        dest_location=None,
        move_type="Internal",
        lot=None,
        owner=None,
        origin=None,
        transfer=None,
        unit_cost=None,
        allow_negative=None,
        skip_stock_level_update=False,
        source_package=None,
        result_package=None,
        move_date=None,
    ):
        """
        Record a stock movement - the single entry point for all stock moves.

        This method:
        1. Validates the move (lot requirements, serial qty, etc.)
        2. Creates an immutable TransferMove record
        3. Updates StockLevel records (source and destination)
        4. Creates CostLayer and StockLedger entries

        Args:
            product_variant: ProductVariant being moved
            quantity: Quantity to move (in product's base UoM)
            source_location: Source Location (required for Internal/Delivery/Scrap)
            dest_location: Destination Location (required for Internal/Receipt)
            move_type: One of Receipt, Delivery, Internal, Adjustment, Scrap
            lot: Lot/Serial for tracked products
            owner: Owner Contact for consignment
            origin: Origin document reference string
            transfer: Optional Transfer record to link
            unit_cost: Unit cost at time of move
            allow_negative: Override product's allow_negative_stock setting
            skip_stock_level_update: If True, only create move record without updating stock levels
            move_date: When the movement happened (its effective date). Defaults to now. A
                date in the past is a back-dated movement: it is refused in the future and
                inside the company's locked period (`assert_datable`), its cost is drawn from
                what was on hand THEN, and moves recorded after it are re-costed.

        Returns:
            The created TransferMove record

        Usage:
            # Simple internal move
            move = await TransferMove.record(
                product_variant=variant,
                quantity=10,
                source_location=stock_loc,
                dest_location=output_loc,
                origin="My Integration",
            )

            # Receipt from supplier
            move = await TransferMove.record(
                product_variant=variant,
                quantity=5,
                dest_location=stock_loc,
                move_type="Receipt",
                lot=lot,
                origin="PO-001",
            )
        """
        from datetime import datetime

        env = env_ctx.get()
        StockLevel = get_model("StockLevel")
        CostLayer = get_model("CostLayer")
        StockLedger = get_model("StockLedger")

        # Fetch related data
        await product_variant.fetch_related("product")
        product = product_variant.product
        await product.fetch_related("uom")

        # Validate lot requirements for tracked products. Adjustments are NOT
        # exempt: an opening balance or inventory-count correction that adds
        # tracked stock without a lot creates a stock level that can never be
        # reserved or picked (reservation skips lotless levels for tracked
        # products). The one carve-out is a move that only removes stock
        # (source set, no dest) — a decrement can be recorded without naming a
        # lot, though callers normally pass one.
        if product.tracking in ["Lot", "Serial"] and not lot:
            adds_stock = dest_location is not None
            if move_type not in ["Adjustment"] or adds_stock:
                raise UserError(
                    t(
                        "Product '{product}' requires lot/serial tracking. A lot must be specified for this move.",
                        product=product.name,
                    )
                )

        # Validate serial quantity
        if product.tracking == "Serial" and lot and quantity != 1:
            raise UserError(
                t(
                    "Serial-tracked product '{product}' must have quantity 1. Got quantity {quantity}.",
                    product=product.name,
                    quantity=quantity,
                )
            )

        # Determine allow_negative from product if not specified
        if allow_negative is None:
            allow_negative = product.allow_negative_stock

        move_company = await get_model("CostLayer").resolve_move_company(
            transfer, source_location, dest_location
        )
        if move_date is None:
            move_date = utc_now()
        else:
            await cls.assert_datable(move_date, move_company)

        # A back-dated issue must not take stock below zero at its own date, nor at any
        # point after it — the same rule `StockLevel.update_quantity` applies to now, carried
        # back to the date the goods actually left.
        if not allow_negative and source_location and move_type not in ("Receipt", "Dropship"):
            await cls._assert_stock_through(
                product_variant, source_location, lot, quantity, move_date
            )

        # The quantity is in stock units, and so is the move (see `uom`, set in `create`).
        move_vals = {
            "product_variant": product_variant,
            "location_from": source_location,
            "location_to": dest_location,
            "quantity": quantity,
            "move_type": move_type,
            "move_date": move_date,
            "origin": origin,
            "pool_tracked": True,
        }

        if transfer:
            move_vals["transfer"] = transfer
        if lot:
            move_vals["lot"] = lot
        if owner:
            move_vals["owner"] = owner
        if unit_cost is not None:
            move_vals["unit_cost"] = unit_cost
        elif product_variant:
            # Cost is per-variant — resolve this variant's cost, not a product-level blend,
            # and express it in the currency the move is valued in rather than the product's.
            # And per company: an average cost is the average of the books the move lands in,
            # which are the warehouse's, not those of whoever is recording it.
            with as_company(move_company.id if move_company else None):
                move_vals["unit_cost"] = await product_variant.get_cost_price_in(
                    move_vals.get("currency")
                )

        # Recording a move and ALL its derived records (cost layers, stock ledger,
        # lot traceability, stock levels) is one system operation. The caller was
        # already authorized at the high-level action (adjust wizard, tracking
        # change, transfer confirm); these ledger/traceability rows are system-
        # maintained and must never depend on the user holding create/write ACLs on
        # internal ledgers (nor may users forge them). Elevate the whole block.
        with elevate():
            move = await cls.create(**move_vals)

            # Create cost and ledger entries
            await CostLayer.create_layers_for_move(move)
            await StockLedger.create_for_transfer_move(move)

            # Auto-create lot traceability entry for every move on a tracked lot
            if lot:
                LotTraceability = get_model("LotTraceability")
                company = None
                if transfer:
                    await transfer.fetch_related("warehouse")
                    if transfer.warehouse:
                        await transfer.warehouse.fetch_related("company")
                        company = transfer.warehouse.company
                await LotTraceability.create(
                    lot=lot,
                    product_variant=product_variant,
                    transfer_move=move,
                    transfer=transfer,
                    move_type=move_type,
                    move_date=move.move_date,
                    location_from=source_location,
                    location_to=dest_location,
                    quantity=quantity,
                    owner=owner,
                    origin=origin,
                    company=company,
                )

            # Update stock levels if not skipped. A kit is excluded on its own merits: it
            # holds no stock of its own (its components do), so a move naming the bundle
            # must not write a level for it — asked of `is_kit` rather than inferred from
            # a `track_inventory` flag a BoM had switched off.
            if not skip_stock_level_update and product.track_inventory and not product.is_kit:
                if move_type == "Adjustment":
                    # Adjustment moves have special handling:
                    # - Only source_location set = negative adjustment (decrease)
                    # - Only dest_location set = positive adjustment (increase)
                    if source_location and not dest_location:
                        await StockLevel.update_quantity(
                            product_variant=product_variant,
                            location=source_location,
                            quantity_change=-quantity,
                            lot=lot,
                            owner=owner,
                            allow_negative=allow_negative,
                            package=source_package,
                        )
                    elif dest_location:
                        await StockLevel.update_quantity(
                            product_variant=product_variant,
                            location=dest_location,
                            quantity_change=quantity,
                            lot=lot,
                            owner=owner,
                            allow_negative=allow_negative,
                            package=result_package,
                        )
                else:
                    # Standard moves: decrease source, increase destination
                    # Decrease source location (not for Receipt) — drawn from the
                    # source package when the line specifies one.
                    #
                    # A Dropship touches NO stock level at either end: the goods go from the
                    # vendor straight to the customer and never exist in our warehouse. The
                    # move and its ledger row are still recorded (the transaction happened,
                    # and it is traceable), but decrementing the Supplier location would
                    # invent negative vendor stock and incrementing the Customer location
                    # would invent stock we never held.
                    if source_location and move_type not in ("Receipt", "Dropship"):
                        await StockLevel.update_quantity(
                            product_variant=product_variant,
                            location=source_location,
                            quantity_change=-quantity,
                            lot=lot,
                            allow_negative=allow_negative,
                            package=source_package,
                        )

                    # Increase destination location (not for Delivery or Scrap) —
                    # placed into the result package when the line specifies one.
                    # Scrap locations are virtual - we don't track stock levels there
                    if dest_location and move_type not in ["Delivery", "Scrap", "Dropship"]:
                        await StockLevel.update_quantity(
                            product_variant=product_variant,
                            location=dest_location,
                            quantity_change=quantity,
                            lot=lot,
                            allow_negative=allow_negative,
                            package=result_package,
                        )
                        # Keep the result package's own location in sync with where
                        # its contents now live.
                        if result_package and result_package.location_id != dest_location.id:
                            await result_package.update(location=dest_location)

        # A move that took the last of a product out of a bin asks for the bin to be
        # confirmed empty — the cheapest count there is, and the one that catches stock the
        # system still believes is somewhere it is not. Not for a count's own adjustment:
        # that IS the count.
        if (
            source_location
            and source_location.location_type == "Storage"
            and move_type not in ("Adjustment", "Receipt", "Dropship")
            and not skip_stock_level_update
            and await get_model("Configuration").get_config("inventory_cycle_counting")
        ):
            left = await StockLevel.filter(
                product_variant=product_variant.id, location=source_location.id,
            ).sum("quantity")
            if not left:
                await get_model("CountRequest").raise_for(source_location, product_variant, "Bin Emptied")

        return move
