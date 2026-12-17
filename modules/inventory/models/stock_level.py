# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from contextvars import ContextVar

from fullfinity.engine.utils import is_zero, round_float

# While a transfer records its moves, the products whose Replenishment rows need a refresh —
# collected and queued once, at the end (see `StockLevel.hold_reorder_refresh`).
_held_reorder_refresh: ContextVar = ContextVar("_held_reorder_refresh", default=None)


# Location types that physically HOLD the goods, as opposed to the virtual counterparts
# stock is booked against when it leaves (customer, supplier, production, adjustment,
# disposal). Quantity sitting in one of these is a unit we actually have somewhere.
_PHYSICAL_LOCATION_TYPES = ("Storage", "Group", "Transit")


async def _get_default_currency(instance):
    """Get currency from company for default value."""
    company = await get_user_company(instance)
    if company:
        await company.fetch_related("currency")
        return company.currency
    return None


def _assert_stock_ledger_managed(records, verb):
    """StockLevel is a projection of the stock ledger, not an editable table. Refuse direct
    update/delete so on-hand can only change through TransferMove (which keeps StockLedger and
    CostLayer in sync). Two exemptions: elevated/system code, and the sanctioned writer
    `update_quantity`, which tags its own write with the `_stock_ledger_write` ctx flag. This is
    the enforcement the model docstring describes — without it a user with write access could
    rewrite `quantity` or drop a quant row with no ledger/cost entry, desyncing stock and
    valuation from the audit trail."""
    if elevate_ctx.get():
        return
    recs = records if isinstance(records, list) else [records]
    for record in recs:
        if record.ctx.get("_stock_ledger_write"):
            return
    raise UserError(
        t(
            "Stock levels cannot be {verb} directly — they are a projection of the stock "
            "ledger. Record an inventory adjustment or transfer instead so the change is "
            "auditable.",
            verb=verb,
        )
    )


class StockLevel(Model):
    """
    Stock level - represents stock at a specific location.

    Stock levels are variant-centric: product_variant is the primary reference.
    The product field is a computed related field from the variant for convenience.
    All stock operations (movements, valuation) should use product_variant.

    IMPORTANT: This is a cache/projection of the StockLedger. While it is mutable
    for performance, all changes MUST come through TransferMove to maintain audit
    integrity. Use update_quantity() with allow_negative=False (default) to enforce
    stock constraints.
    """

    _verbose_name = "Stock Level"
    _name_field = "product_variant"
    _order_by = ["product_variant ASC", "location ASC"]
    # Composite indexes for common query patterns
    _composite_indexes = [
        ("product_variant", "location", "lot"),
        ("product_variant", "location"),
    ]

    # Primary reference - the variant (required)
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="stock_levels",
        required=True,
        description="Product",
        on_delete="CASCADE",
        hint="The specific product variant this stock level represents.",
    )

    # Related field to product template (for convenience/filtering)
    product = ManyToOne(
        "Product",
        related_name="stock_levels",
        description="Product Template",
        on_delete="CASCADE",
        related_field="product_variant__product",
        store=False,
        hint="Product template (computed from variant).",
    )
    uom = ManyToOne(
        "UoM",
        related_name="stock_levels",
        description="Unit of Measure",
        on_delete="RESTRICT",
        related_field="product_variant__product__uom",
        store=False,
    )
    location = ManyToOne(
        "Location",
        related_name="stock_levels",
        required=True,
        description="Location",
        on_delete="CASCADE",
    )
    # Whether this row sits on a shelf or against a booking counterpart, carried onto the
    # quant so a view can ask. `_PHYSICAL_LOCATION_TYPES` is the answer the adjustment
    # path keys on, and a Q-expression in a view cannot walk `location__location_type` —
    # it reads the row it was handed. Without this the Adjust Quantity row action would be
    # offered on the Customers/Suppliers/Production rows it then refuses.
    location_type = Selection(
        choices=["Storage", "Supplier", "Customer", "Adjustment", "Production", "Transit", "Disposal", "Group"],
        related_field="location__location_type",
        store=False,
        description="Location Type",
        hint="Where this row sits: a place goods physically rest, or a booking counterpart.",
    )
    quantity = Float(default=0.0, precision="uom__rounding", description="Quantity on Hand", suffix_field="uom")

    # Reserved quantity - computed from StockReservation records, never stored
    # This avoids sync issues that plague mutable reserved_quantity patterns
    reserved_quantity = Float(
        default=0.0,
        precision="uom__rounding",
        description="Reserved Quantity",
        calculate="compute_reserved_quantity",
        store=False,
        suffix_field="uom",
    )

    # What a unit of this stock is carried at: the open cost layers at this exact (variant,
    # location, lot) — the same pool the stock ledger and the books value. It was a stored
    # column that nothing ever wrote, so every row of every database read 0 beside a correct
    # ledger. Derived, never stored: the layers are the one source of truth.
    unit_cost = Monetary(
        default=0.0,
        description="Unit Cost",
        currency_field="currency",
        calculate="compute_unit_cost",
        store=False,
        hint="What one unit of this stock is valued at, from the receipts it came from.",
    )
    currency = ManyToOne(
        "Currency",
        related_name="stock_levels",
        description="Currency",
        default=lambda self: _get_default_currency(self),
        on_delete="SET NULL",
    )

    # Computed value
    total_value = Monetary(
        default=0.0,
        description="Total Value",
        currency_field="currency",
        calculate="compute_total_value",
        store=False,
    )

    # Lot tracking
    lot = ManyToOne(
        "Lot",
        related_name="stock_levels",
        description="Lot/Serial",
        on_delete="CASCADE",
        hint="Lot or serial number for tracked products",
    )

    # Owner tracking (for consignment stock)
    owner = ManyToOne(
        "Contact",
        related_name="owned_stock_levels",
        description="Owner",
        on_delete="SET NULL",
        hint="Owner of the stock. If empty, stock is owned by the company. Used for consignment tracking.",
    )

    # Package tracking
    package = ManyToOne(
        "Package",
        related_name="stock_levels",
        description="Package",
        on_delete="SET NULL",
        hint="Package containing this stock (box, pallet, etc.).",
    )

    # Company scoping - derived from location's warehouse
    # This ensures proper multi-company data isolation
    company = ManyToOne(
        "Company",
        related_name="stock_levels",
        description="Company",
        related_field="location__warehouse__company",
        on_delete="CASCADE",
    )

    # Available quantity computed
    available_quantity = Float(
        default=0.0,
        precision="uom__rounding",
        description="Available Quantity",
        calculate="compute_available_quantity",
        store=False,
        suffix_field="uom",
    )

    # Incoming/Outgoing quantities (from pending transfers)
    incoming_quantity = Float(
        default=0.0,
        precision="uom__rounding",
        description="Incoming",
        calculate="compute_incoming_quantity",
        store=False,
        suffix_field="uom",
    )
    outgoing_quantity = Float(
        default=0.0,
        precision="uom__rounding",
        description="Outgoing",
        calculate="compute_outgoing_quantity",
        store=False,
        suffix_field="uom",
    )

    async def get_default_currency(self):
        """Get currency from company."""
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            return company.currency
        return None

    @Model.calculate()
    async def compute_unit_cost(self):
        records = [record for record in self]
        costs = await get_model("StockLevel")._open_layer_unit_costs(
            [(r.product_variant_id, r.location_id, r.lot_id) for r in records]
        )
        for record in records:
            record.unit_cost = costs.get((record.product_variant_id, record.location_id, record.lot_id), 0.0)

    @Model.calculate()
    async def compute_total_value(self):
        records = [record for record in self]
        costs = await get_model("StockLevel")._open_layer_unit_costs(
            [(r.product_variant_id, r.location_id, r.lot_id) for r in records]
        )
        for record in records:
            unit = costs.get((record.product_variant_id, record.location_id, record.lot_id), 0.0)
            record.total_value = record.quantity * unit

    async def _open_layer_unit_costs(cls, keys):
        """{(variant_id, location_id, lot_id): unit cost} of the stock still on hand at each
        key, from its open cost layers — one grouped query for any number of keys. A key with
        no open layer (stock that carries no value, or negative stock) is absent."""
        keys = [k for k in keys if k[0] and k[1]]
        if not keys:
            return {}
        rows = (
            await get_model("CostLayer")
            .filter(
                Q(product_variant__in=list({k[0] for k in keys}))
                & Q(location__in=list({k[1] for k in keys}))
                & Q(remaining_qty__gt=0)
            )
            .order_by()
            .annotate(qty=Sum("remaining_qty"), value=Sum("remaining_value"))
            .group_by("product_variant__id", "location__id", "lot__id")
            .all()
        )
        costs = {}
        for row in rows:
            qty = float(row.get("qty") or 0.0)
            if qty > 0:
                key = (row["product_variant__id"], row["location__id"], row["lot__id"])
                costs[key] = round_float(float(row.get("value") or 0.0) / qty, digits=4)
        return costs

    @Model.calculate()
    async def compute_reserved_quantity(self):
        """
        Compute reserved quantity from StockReservation records.

        This is computed on-demand rather than stored, avoiding sync issues
        that can cause inventory discrepancies.
        """
        records = [record for record in self]
        for record in records:
            record.reserved_quantity = 0
        ids = [record.id for record in records if record.id]
        if not ids:
            return

        # Both totals come off the SAME rows, so they ride in ONE grouped query for the
        # whole page — this used to be two sums per stock level, and `reserved_quantity`
        # is non-stored and sits on the stock-level list.
        rows = (
            await get_model("StockReservation")
            .filter(stock_level__in=ids, state__in=["Reserved", "Partially Consumed"])
            .order_by()
            .annotate(reserved=Sum("quantity"), consumed=Sum("quantity_consumed"))
            .group_by("stock_level__id")
            .all()
        )
        by_level = {
            row["stock_level__id"]: (row.get("reserved") or 0) - (row.get("consumed") or 0)
            for row in rows
        }
        for record in records:
            record.reserved_quantity = by_level.get(record.id, 0)

    @Model.calculate("quantity", "reserved_quantity")
    async def compute_available_quantity(self):
        for record in self:
            record.available_quantity = record.quantity - record.reserved_quantity

    @Model.validate("lot", "quantity")
    async def validate_serial_quantities(self):
        """Ensure serial-tracked lots never exceed quantity 1."""
        if not self.lot:
            return
        await self.fetch_related("lot")
        if self.lot.lot_type == "Serial":
            if (self.quantity) > 1:
                raise UserError("Serial-tracked stock cannot have quantity greater than 1.")
            # Note: reserved_quantity validation is handled in StockReservation
            # since reserved_quantity is now computed from reservations

    async def compute_incoming_quantity(self):
        """Compute incoming quantity from pending receipts/transfers."""
        env = env_ctx.get()
        TransferLine = get_model("TransferLine")

        for record in self:
            await record.fetch_related("location", "product_variant")

            # Sum planned_qty from confirmed transfer lines targeting this location
            incoming = await TransferLine.filter(
                product_variant=record.product_variant,
                dest_location=record.location,
                transfer__state__in=["Waiting", "Ready", "In Progress"],
                transfer__transfer_type__move_type__eq="Receipt",
            ).sum("planned_qty")

            record.incoming_quantity = incoming or 0

    async def compute_outgoing_quantity(self):
        """Compute outgoing quantity from pending deliveries/transfers."""
        env = env_ctx.get()
        TransferLine = get_model("TransferLine")

        for record in self:
            await record.fetch_related("location", "product_variant")

            # Sum planned_qty from confirmed transfer lines sourcing from this location
            outgoing = await TransferLine.filter(
                product_variant=record.product_variant,
                source_location=record.location,
                transfer__state__in=["Waiting", "Ready", "In Progress"],
                transfer__transfer_type__move_type__in=["Delivery", "Internal"],
            ).sum("planned_qty")

            record.outgoing_quantity = outgoing or 0

    async def _assert_serial_not_held_elsewhere(cls, lot, location, stock_level):
        """Refuse to put a serial on hand while it is already on hand somewhere else.

        A serial number names ONE physical unit, so it can only be in one place. The
        per-row check above only sees the quant it is about to change, which catches
        "quantity 2 in one bin" but not "quantity 1 in two bins" — and the second is the
        one that actually happens: an adjustment or a count adds a serial that is still
        recorded in its old location, or a receipt takes in a number already held. From
        then on the serial's availability, reservations and history describe two units
        that don't exist.

        Only quantity sitting in a location that physically HOLDS the goods counts —
        storage, a location group, or in transit between warehouses. The virtual
        locations (customer, supplier, production, adjustment, disposal) are accounting
        counterparts, not places; a serial that was sold, consumed or written off has
        left our stock, and re-introducing it (goods came back outside the return flow,
        a mis-scan shipped the wrong unit) is a legitimate adjustment this must not block.

        A normal transfer never trips it: a move decrements its source before it
        increments its destination, so by the time the destination is written the serial
        is no longer on hand at the source.
        """
        held = cls.filter(
            lot=lot,
            quantity__gt=0,
            location__location_type__in=list(_PHYSICAL_LOCATION_TYPES),
        )
        if stock_level:
            held = held.filter(id__neq=stock_level.id)
        existing = await held.prefetch_related("location").first()
        if not existing:
            return
        raise UserError(
            t(
                "Serial '{lot}' is already on hand at '{held_at}' — move it to '{target}', "
                "or set its quantity at '{held_at}' to 0 first.",
                lot=lot.name,
                held_at=(existing.location.complete_name or existing.location.name)
                if existing.location
                else "another location",
                target=location.complete_name or location.name,
            )
        )

    def physical(cls, *conditions, **filters):
        """The quant rows that are stock we HAVE — the one answer to "what is on hand".

        A move books its counterpart against a virtual location (production, customer,
        supplier, adjustment, disposal), and that location holds a StockLevel row too:
        producing 22 units leaves +22 in Stock and −22 in Production. A warehouse's
        Production location sits inside the warehouse, so a total over every row of a
        product — or every row of a warehouse — nets each finished unit against its own
        production and reports 0 on hand. Any total that means "how many do we have"
        starts here; a query naming one location already knows which kind it is.
        """
        return cls.filter(
            *conditions,
            location__location_type__in=list(_PHYSICAL_LOCATION_TYPES),
            **filters,
        )

    async def get_quantity(cls, product_variant, location, lot=None):
        """
        Get on-hand quantity for a product variant at a location.

        On-hand at a location is spread over several quant rows — one per
        lot/serial, owner and package — so this AGGREGATES them. Reading a single
        row instead reported an arbitrary slice of the stock: a serial-tracked
        product with two serials on hand read as 1 (the first serial's row), which
        is what the Adjust Quantity wizard and the reorder rules displayed.

        Passing `lot` narrows to that lot's stock; omitting it means "everything at
        this location", not "the lot-less row".

        Args:
            product_variant: ProductVariant record (required - variant-centric)
            location: Location record
            lot: Optional Lot record — narrows the total to that lot/serial
        """
        filters = {"product_variant": product_variant, "location": location}
        if lot:
            filters["lot"] = lot

        return await cls.filter(**filters).sum("quantity") or 0

    async def get_loose_quantity(cls, product_variant, location, lot=None):
        """On-hand of the ONE loose quant row — company-owned, unpackaged — at this key.

        This is the row a plain adjustment or transfer moves, so it is the figure to
        compare a counted quantity against: consignment (owner) and packaged stock sit
        on their own rows and are not touched by an adjustment that names neither.
        Use `get_quantity` for the location's total on-hand instead.
        """
        level = await cls._find_level(product_variant, location, lot)
        return level.quantity if level else 0

    async def get_quantity_by_product(cls, product, location, lot=None):
        """
        Get total quantity for all variants of a product at a location.
        Convenience method for aggregate queries.

        Uses database aggregation to avoid N+1 query issues.

        Args:
            product: Product record (template)
            location: Location record
            lot: Optional Lot record
        """
        filters = Q(product_variant__product=product.id) & Q(location=location.id)
        if lot:
            filters = filters & Q(lot=lot.id)

        return await cls.filter(filters).sum("quantity") or 0

    async def action_adjust_quantity(self):
        """Count these rows — opens the Adjust Quantity grid on exactly them.

        This list is a read-only projection (`_assert_stock_ledger_managed`), so a
        correction is made where every correction is made: as an adjustment move. The
        wizard is the writer; this is the way in from the rows the user is already
        looking at.

        Reached per row from the Stock Levels list, where the action is offered only on
        rows it can count (the same shape `_loose_quants` takes). The guards below still
        cover the whole set: the method is public, so an API caller can hand it several
        rows, and they must belong to one product — one wizard counts one product.
        """
        variants = {}
        for level in self:
            await level.fetch_related("product_variant", "location", "owner", "package")
            if level.owner or level.package:
                raise UserError(
                    t(
                        "'{name}' is consignment or packaged stock — it is counted with "
                        "its owner or package, not by a plain adjustment.",
                        name=level.display_name,
                    )
                )
            if level.location and level.location.location_type not in _PHYSICAL_LOCATION_TYPES:
                raise UserError(
                    t(
                        "'{location}' is a booking counterpart, not a place goods sit — "
                        "there is nothing to count there.",
                        location=level.location.name,
                    )
                )
            if level.product_variant:
                variants[level.product_variant.id] = level.product_variant

        if not variants:
            raise UserError("Select the stock you want to count.")
        if len(variants) > 1:
            # One wizard is one product: its rows share an on-hand total, a tracking mode
            # and a unit. Several products at once is an Inventory Count — the document
            # built for that job.
            raise UserError(
                "These rows belong to different products. Count one product here, or "
                "start an Inventory Count to cover several at once."
            )

        variant = next(iter(variants.values()))
        return {
            "type": "wizard",
            "model": "AdjustQuantityWizard",
            "title": t("Adjust Quantity"),
            "ctx": {
                "default_product_variant": variant.id,
                "quant_ids": [level.id for level in self],
            },
        }

    async def _refresh_reorder_flags(cls, records):
        """Queue a refresh of the Replenishment rows of what just moved.

        The rows are stored (so the screen can be filtered and grouped) and their input is the
        quantity on these rows, which no compute dependency can reach from them. So the write
        that changes the answer is the one that has to ask for the refresh.
        """
        variants = {r.product_variant_id for r in records if r.product_variant_id}
        locations = {r.location_id for r in records if r.location_id}
        if not variants or not locations:
            return
        held = _held_reorder_refresh.get()
        if held is not None:
            held[0].update(variants)
            held[1].update(locations)
            return
        await get_model("ReplenishmentNeed").queue_refresh(variants)

    def hold_reorder_refresh(cls):
        """Collect the Replenishment refreshes stock writes would each queue, until
        `release_reorder_refresh` queues them once — one job for a whole transfer rather than
        one per line. Returns the token to release with."""
        return _held_reorder_refresh.set((set(), set()))

    async def release_reorder_refresh(cls, token, refresh=True):
        """Stop collecting and queue one refresh for every product touched. `refresh=False`
        when the work failed and is rolling back."""
        variants, locations = _held_reorder_refresh.get()
        _held_reorder_refresh.reset(token)
        if refresh and variants and locations:
            await get_model("ReplenishmentNeed").queue_refresh(variants)

    async def create(cls, records):
        """On-hand is ledger-managed — a quant only comes into existence through a TransferMove
        (which also writes StockLedger + CostLayer). Direct creation would fabricate on-hand
        with no ledger/cost trail (see `_assert_stock_ledger_managed`)."""
        _assert_stock_ledger_managed(records, "created")
        result = await super().create(records)
        await cls._refresh_reorder_flags(result)
        return result

    async def update(cls, records, **vals):
        """On-hand is ledger-managed — refuse direct edits (see `_assert_stock_ledger_managed`)."""
        _assert_stock_ledger_managed(records, "modified")
        result = await super().update(records, **vals)
        if "quantity" in vals:
            await cls._refresh_reorder_flags(records)
        return result

    async def delete(cls, records):
        """A quant row can't be deleted directly — that would drop on-hand with no ledger entry."""
        _assert_stock_ledger_managed(records, "deleted")
        # Read the scope BEFORE the rows go — afterwards there is nothing to read it from.
        variants = {r.product_variant_id for r in records if r.product_variant_id}
        locations = {r.location_id for r in records if r.location_id}
        result = await super().delete(records)
        if variants and locations:
            await get_model("ReplenishmentNeed").queue_refresh(variants)
        return result

    async def update_quantity(
        cls,
        product_variant,
        location,
        quantity_change,
        lot=None,
        owner=None,
        currency=None,
        allow_negative=False,
        package=None,
        _internal=False,
    ):
        """
        Update stock level quantity with delta. Creates stock level if doesn't exist.
        Returns the updated/created stock level.

        IMPORTANT: This method should only be called from Transfer validation flow
        or inventory adjustments. Direct calls bypass the audit trail.

        Args:
            product_variant: ProductVariant record (required - variant-centric)
            location: Location record
            quantity_change: Quantity delta (positive for increase, negative for decrease)
            lot: Optional Lot record for tracked products
            owner: Optional Contact record for consignment stock (None = company-owned)
            currency: Optional currency for the cost
            allow_negative: If False (default), raises error if resulting quantity < 0
            _internal: Set to True when called from Transfer._update_stock_levels() or
                      InventoryCount. External callers should not set this flag.

        Raises:
            UserError: If resulting quantity would be negative and allow_negative=False
            UserError: If serial-tracked lot would have quantity > 1
            UserError: If a serial-tracked lot would be on hand in two places at once
            UserError: If stock is added for a lot/serial-tracked product with no lot
        """
        filters = {"product_variant": product_variant, "location": location}
        # Lot-less stock is a DISTINCT level from lotted stock at the same location
        # (mirrors the owner/package handling below). A bare `lot=None` that dropped
        # the filter would match ANY lot and corrupt a lotted level when adjusting
        # the loose one — so pin it to the lot-less row explicitly.
        if lot:
            filters["lot"] = lot
        else:
            filters["lot__isnull"] = True
        if owner:
            filters["owner"] = owner
        else:
            filters["owner__isnull"] = True
        # Packaged stock is a distinct level from loose stock at the same location,
        # so scope the lookup by package (mirrors the owner handling above).
        if package:
            filters["package"] = package
        else:
            filters["package__isnull"] = True

        stock_level = await cls.filter(**filters).skip_calculated_fields().first()

        # Virtual locations (Production, Supplier, Customer, etc.) always allow negative
        # stock because they are accounting constructs, not physical storage.
        if not allow_negative and location.location_type not in ("Storage", "Group"):
            allow_negative = True

        # Validate serial-tracked lots cannot exceed quantity 1
        if lot:
            if lot.lot_type == "Serial":
                current_qty = stock_level.quantity if stock_level else 0
                new_qty = current_qty + quantity_change
                if new_qty > 1:
                    raise UserError(
                        t(
                            "Serial number '{lot}' cannot have quantity greater than 1. "
                            "Current: {current_qty}, Change: {quantity_change}, Result: {new_qty}",
                            lot=lot.name,
                            current_qty=current_qty,
                            quantity_change=quantity_change,
                            new_qty=new_qty,
                        )
                    )
                if quantity_change > 0 and new_qty > 0:
                    await cls._assert_serial_not_held_elsewhere(lot, location, stock_level)
        elif quantity_change > 0 and location.location_type in ("Storage", "Group"):
            # The converse rule, and the one that was missing: a TRACKED product cannot
            # take on stock without its lot. A lot-less level for a tracked product is a
            # phantom — reservation skips lot-less levels for tracked products, so it
            # reads as on hand on every report while nothing can ever pick or consume it.
            # `TransferMove.record` enforces this on the ledger path; the same rule belongs
            # here, at the primitive, for anything that reaches it directly.
            #
            # Scoped to a POSITIVE change into physical storage on purpose: draining or
            # writing off pre-existing lot-less stock has to stay possible, including the
            # consolidation a tracking *disable* performs (which runs after the field has
            # already flipped to "None", so it never reaches this branch anyway).
            await product_variant.fetch_related("product")
            product = product_variant.product
            if product and product.tracking in ("Lot", "Serial"):
                variant_name = product_variant.name or product.name
                loc_name = location.complete_name or location.name
                if product.tracking == "Serial":
                    raise UserError(
                        t(
                            "'{variant}' is tracked by serial number. Stock cannot be added "
                            "at '{location}' without one.",
                            variant=variant_name,
                            location=loc_name,
                        )
                    )
                raise UserError(
                    t(
                        "'{variant}' is tracked by lot number. Stock cannot be added "
                        "at '{location}' without one.",
                        variant=variant_name,
                        location=loc_name,
                    )
                )

        if stock_level:
            new_qty = stock_level.quantity + quantity_change

            # Reserved-stock protection (physical locations only): stock promised to one
            # document must not be silently consumed by another. The validating transfer
            # consumes its OWN reservations before this decrement runs, so any quantity
            # still reserved against this level belongs to other documents.
            enforce_reserved = location.location_type in ("Storage", "Group") and quantity_change < 0
            reserved_floor = 0
            if enforce_reserved:
                StockReservation = get_model("StockReservation")
                reserved_floor = await StockReservation.get_reserved_quantity_for_stock_level(stock_level)

            # Validate non-negative stock unless explicitly allowed
            if not allow_negative and new_qty < 0:
                await product_variant.fetch_related("product")
                # name and complete_name are stored scalar fields, already loaded
                variant_name = product_variant.name or product_variant.product.name
                loc_name = location.complete_name or location.name
                raise UserError(
                    t(
                        "Insufficient stock for '{variant}' at '{location}'. "
                        "Available: {available}, Requested: {requested}",
                        variant=variant_name,
                        location=loc_name,
                        available=stock_level.quantity,
                        requested=-quantity_change,
                    )
                )

            # Even when on-hand would cover it, refuse to dip into another document's
            # reservation — that is what leaves "Reserved" deliveries with no stock.
            if not allow_negative and new_qty < reserved_floor:
                await product_variant.fetch_related("product")
                variant_name = product_variant.name or product_variant.product.name
                loc_name = location.complete_name or location.name
                raise UserError(
                    t_plural(
                        "Cannot consume '{variant}' at '{location}': "
                        "{reserved} unit is reserved for other documents and only "
                        "{on_hand} are on hand. Unreserve those documents first.",
                        "Cannot consume '{variant}' at '{location}': "
                        "{reserved} units are reserved for other documents and only "
                        "{on_hand} are on hand. Unreserve those documents first.",
                        count=reserved_floor,
                        variant=variant_name,
                        location=loc_name,
                        reserved=f"{reserved_floor:g}",
                        on_hand=f"{stock_level.quantity:g}",
                    )
                )

            update_vals = {"quantity": new_qty}

            if currency is not None:
                update_vals["currency"] = currency

            # Tag the write so the ledger-managed guard on update() lets it through: this IS
            # the sanctioned path (a TransferMove-driven quantity change), not a direct edit.
            await stock_level.with_ctx(_stock_ledger_write=True).update(**update_vals)

            # Negative-stock products bypass the floor above; if this move pushed on-hand
            # below the reserved level, release the now-unbacked reservations so the
            # affected documents fall back to Waiting instead of lying about availability.
            if allow_negative and enforce_reserved and new_qty < reserved_floor:
                await get_model("StockReservation").reconcile_stock_level(stock_level)

            return stock_level
        else:
            # Creating new stock level - validate initial quantity
            if not allow_negative and quantity_change < 0:
                await product_variant.fetch_related("product")
                # name and complete_name are stored scalar fields, already loaded
                variant_name = product_variant.name or product_variant.product.name
                loc_name = location.complete_name or location.name
                raise UserError(
                    t(
                        "Cannot create negative stock for '{variant}' at '{location}'. Requested: {requested}",
                        variant=variant_name,
                        location=loc_name,
                        requested=quantity_change,
                    )
                )

            # Create new stock level - derive company from location's warehouse
            await location.fetch_related("warehouse")
            company = None
            if location.warehouse:
                await location.warehouse.fetch_related("company")
                company = location.warehouse.company

            create_vals = {
                "product_variant": product_variant,
                "location": location,
                "quantity": quantity_change,
                "company": company,
            }
            if lot:
                create_vals["lot"] = lot
            if owner:
                create_vals["owner"] = owner
            if package:
                create_vals["package"] = package
            if currency is not None:
                create_vals["currency"] = currency

            return await cls.create(**create_vals)

    async def _find_level(cls, product_variant, location, lot=None, owner=None, package=None):
        """Locate the single StockLevel row for an exact key, matching NULLs
        precisely (a bare ``lot=None`` filter would match any lot)."""
        filters = {"product_variant": product_variant, "location": location}
        filters["lot"] = lot if lot else None
        if not lot:
            del filters["lot"]
            filters["lot__isnull"] = True
        if owner:
            filters["owner"] = owner
        else:
            filters["owner__isnull"] = True
        if package:
            filters["package"] = package
        else:
            filters["package__isnull"] = True
        return await cls.filter(**filters).first()

    async def _remaining_unit_cost(cls, product_variant, location, lot=None):
        """Weighted-average unit cost of the stock still on hand at this exact
        (location, lot) key, from its open cost layers — the value a Relabel
        carries onto the new lot so total valuation is unchanged. Falls back to
        the product's cost when there are no open layers (e.g. negative stock)."""
        key = (product_variant.id, location.id, lot.id if lot else None)
        costs = await cls._open_layer_unit_costs([key])
        if key in costs:
            return costs[key]
        return round(await product_variant.get_cost_price() or 0, 4)

    async def _repeg_reservations(cls, product_variant, location, from_lot, to_lot, owner=None, package=None):
        """Move merely-*Reserved* reservations from the source lot's level onto
        the destination lot's level, and rewrite the owning transfer line's lot
        so what gets picked agrees with what's reserved. A Relabel changes the
        lot label, not the quantity/location/document a reservation guarantees —
        on-hand at the location is unchanged, so every re-peg stays backed.
        Partially-Consumed reservations are handled (blocked) upstream."""
        StockReservation = get_model("StockReservation")
        TransferLine = get_model("TransferLine")
        old_level = await cls._find_level(product_variant, location, from_lot, owner, package)
        new_level = await cls._find_level(product_variant, location, to_lot, owner, package)
        if not old_level or not new_level:
            return
        reservations = await StockReservation.filter(stock_level=old_level, state="Reserved").all()
        # System bookkeeping during a lot relabel (triggered by a product tracking
        # toggle — inventory_user has write on Product but not StockReservation).
        # Re-pegging reservations to the new lot is a consequence, so elevate it.
        with elevate():
            for reservation in reservations:
                await reservation.update(stock_level=new_level, lot=to_lot)
                lines = await TransferLine.filter(reservation=reservation).all()
                for line in lines:
                    # The reservation was moved to `to_lot` just above, so line and reservation
                    # agree the moment this lands — TransferLine's lot sync sees nothing to do
                    # and leaves this relabel alone.
                    await line.update(lot=to_lot)

    async def _release_level_reservations(cls, stock_level):
        """Release every *Reserved* reservation on a level and strip its now-
        unbacked transfer lines, flipping affected transfers back to Waiting so
        they re-reserve cleanly. Used when a migration can't carry a reservation
        forward as-is (splitting a qty-N reservation into single-unit serials)."""
        StockReservation = get_model("StockReservation")
        TransferLine = get_model("TransferLine")
        Transfer = get_model("Transfer")
        reservations = await StockReservation.filter(stock_level=stock_level, state="Reserved").all()
        affected_transfer_ids = set()
        for reservation in reservations:
            await reservation.release()
            lines = await TransferLine.filter(reservation=reservation).all()
            if lines:
                await TransferLine.delete(lines)
            if reservation.origin_model == "Transfer" and reservation.origin_id:
                affected_transfer_ids.add(reservation.origin_id)
        for transfer_id in affected_transfer_ids:
            transfer = await Transfer.filter(id=transfer_id).first()
            if transfer and transfer.state in ["Waiting", "Ready"]:
                await transfer._check_availability()
                await transfer.save()

    async def prune_dead_levels(cls, product_variant, lotted):
        """Drop the variant's *empty* quant rows on a key that can no longer hold stock.

        A tracked product's stock lives on per-lot levels and an untracked one's on
        the lot-less level, so after a tracking change every row on the other side is
        a dead key — it can never be filled again, yet it lingers on Stock Levels as a
        0 / 0 / 0 line and would seed a lot-less line on a count sheet for a tracked
        product. ``lotted`` selects the side to clear (True = the lotted rows, after
        tracking was disabled; False = the lot-less row, after it was enabled).

        Only genuinely empty rows carrying no *live* reservation are dropped: a row that
        still holds stock is the caller's to migrate first (see
        ``Product._migrate_tracking``), and a live reservation is a promise to a document
        that must be re-pegged or released rather than deleted underneath it. Spent
        (Consumed/Released) reservations are history, not a claim on the row — they
        outlive it with a null level (the FK is SET NULL).
        """
        StockReservation = get_model("StockReservation")
        levels = await cls.filter(
            **{"product_variant": product_variant, "lot__isnull": not lotted}
        ).all()
        # System cleanup following a tracking change — the user holds write on Product,
        # not on the ledger projection (same elevation as the reservation re-peg above).
        with elevate():
            for level in levels:
                if not is_zero(level.quantity):
                    continue
                live = await StockReservation.filter(
                    stock_level=level, state__in=["Reserved", "Partially Consumed"]
                ).count()
                if live:
                    continue
                await cls.delete(level)

    async def relabel(
        cls,
        *,
        product_variant,
        location,
        from_lot,
        to_lot,
        quantity,
        owner=None,
        package=None,
        origin="Tracking Change",
    ):
        """Value-neutral relabel of ``quantity`` (signed) at ``location`` from
        lot ``from_lot`` to ``to_lot`` — either may be ``None``. On-hand at the
        location and total valuation are unchanged: the destination lot gains
        the source lot's current remaining value, the source lot is zeroed, and
        merely-*Reserved* reservations follow the stock onto the new lot. Emitted
        as two audited ``Adjustment`` moves (so ledger, cost layers and lot
        traceability all stay consistent).

        The caller must have handled Partially-Consumed reservations first — a
        picking mid-execution can't be relabelled (see Product._migrate_tracking).
        """
        if not quantity:
            return
        TransferMove = get_model("TransferMove")
        unit_cost = await cls._remaining_unit_cost(product_variant, location, from_lot)

        async def _adjust(lot, delta, cost=None):
            if delta > 0:
                await TransferMove.record(
                    product_variant=product_variant,
                    quantity=delta,
                    dest_location=location,
                    move_type="Adjustment",
                    lot=lot,
                    owner=owner,
                    origin=origin,
                    unit_cost=cost,
                    allow_negative=True,
                    result_package=package,
                )
            elif delta < 0:
                await TransferMove.record(
                    product_variant=product_variant,
                    quantity=-delta,
                    source_location=location,
                    move_type="Adjustment",
                    lot=lot,
                    owner=owner,
                    origin=origin,
                    allow_negative=True,
                    source_package=package,
                )

        # 1. Destination lot gains the stock, carrying the source lot's value.
        await _adjust(to_lot, quantity, cost=unit_cost)
        # 2. Reservations follow the stock onto the destination lot.
        await cls._repeg_reservations(product_variant, location, from_lot, to_lot, owner, package)
        # 3. Source lot is zeroed — its reservations are gone, so no floor trip.
        await _adjust(from_lot, -quantity)

    async def get_available_quantity(cls, product_variant, location, lot=None, owner=None):
        """
        Get available (unreserved) quantity for a product variant at a location.

        Args:
            product_variant: ProductVariant record
            location: Location record
            lot: Optional Lot record for tracked products
            owner: Optional Contact record for consignment stock

        Returns:
            Available quantity (on_hand - reserved)
        """
        filters = {"product_variant": product_variant, "location": location}
        if lot:
            filters["lot"] = lot
        if owner:
            filters["owner"] = owner
        else:
            filters["owner__isnull"] = True

        stock_levels = await cls.filter(**filters).all()

        return sum(max(0, sl.quantity - sl.reserved_quantity) for sl in stock_levels)

    async def check_availability(cls, product_variant, location, quantity, lot=None):
        """
        Check if the requested quantity is available at the location.

        Args:
            product_variant: ProductVariant record
            location: Location record
            quantity: Required quantity
            lot: Optional Lot record for tracked products

        Returns:
            Tuple of (is_available: bool, available_qty: float)
        """
        available = await cls.get_available_quantity(product_variant, location, lot)
        return (available >= quantity, available)

    async def get_stock_levels_for_reservation(
        cls, product_variant, location, quantity, lot=None, owner=None, strategy="FIFO"
    ):
        """
        Get stock levels that can fulfill a reservation request.

        Returns stock levels in order based on removal strategy (FIFO by default).
        Does not create reservations - just identifies which stock levels to use.

        Args:
            product_variant: ProductVariant record
            location: Location record
            quantity: Required quantity
            lot: Optional Lot record for tracked products
            owner: Optional Contact record for consignment stock (None = company-owned)
            strategy: Removal strategy - "FIFO", "LIFO", or "FEFO"

        Returns:
            List of tuples: [(stock_level, quantity_to_reserve), ...]
        """
        filters = {"product_variant": product_variant, "location": location}
        if lot:
            filters["lot"] = lot
        if owner:
            filters["owner"] = owner
        else:
            filters["owner__isnull"] = True

        # Determine sort order based on strategy
        if strategy == "LIFO":
            sort_order = "id DESC"
        elif strategy == "FEFO":
            # FEFO: First Expired, First Out - sort by lot expiration date
            sort_order = "lot__expiration_date ASC"
        else:  # FIFO (default)
            sort_order = "id ASC"

        stock_levels = await cls.filter(**filters).sort(sort_order).all()

        result = []
        remaining = quantity

        for stock_level in stock_levels:
            if remaining <= 0:
                break

            available = max(0, stock_level.quantity - stock_level.reserved_quantity)
            if available <= 0:
                continue

            to_reserve = min(available, remaining)
            result.append((stock_level, to_reserve))
            remaining -= to_reserve

        return result

    async def _ledger_balance(cls, product, location, lot=None):
        """The ledger's on-hand balance for a product at a location.

        ``StockLedger.running_balance`` is a per-(product, location, lot) running total,
        so the balance for a whole location is the sum of the latest entry of EACH lot
        (plus the lot-less series) — taking the single most recent entry would report
        whichever lot happened to move last as if it were the entire location.
        """
        StockLedger = get_model("StockLedger")
        base = {"product": product, "location": location}
        if lot:
            latest = await StockLedger.filter(**base, lot=lot).order_by("transaction_date DESC", "id DESC").first()
            return latest.running_balance if latest else 0

        entries = await StockLedger.filter(**base).order_by("transaction_date DESC", "id DESC").all()
        balance = 0
        seen_lots = set()
        for entry in entries:
            if entry.lot_id in seen_lots:
                continue
            seen_lots.add(entry.lot_id)
            balance += entry.running_balance
        return balance

    async def verify_against_ledger(cls, product_variant, location, lot=None):
        """
        Verify that stock level quantity matches the StockLedger running balance.

        This is an audit method to detect any drift between the StockLevel (cache)
        and the StockLedger (source of truth).

        Args:
            product_variant: ProductVariant record
            location: Location record
            lot: Optional Lot record

        Returns:
            Tuple of (matches: bool, stock_level_qty: float, ledger_qty: float)

        Raises:
            UserError: If there's a mismatch (optional, based on raise_on_mismatch)
        """
        env = env_ctx.get()
        StockLedger = get_model("StockLedger")

        # Get stock level quantity — aggregated, since on-hand at a location is spread
        # over one quant row per lot/owner/package.
        stock_level_qty = await cls.get_quantity(product_variant, location, lot)

        # Get ledger balance. `running_balance` is maintained PER lot (a lot-less entry
        # carries the lot-less balance), so a whole-location figure is the sum of each
        # lot's latest balance — never one lot's balance standing in for all of them.
        await product_variant.fetch_related("product")
        ledger_qty = await cls._ledger_balance(product_variant.product, location, lot)

        # Compare with tolerance for floating point
        matches = abs(stock_level_qty - ledger_qty) < 0.001

        return (matches, stock_level_qty, ledger_qty)

    async def rebuild_from_ledger(cls, product_variant, location, lot=None):
        """
        Rebuild stock level quantity from the StockLedger.

        This is a recovery method to fix any drift between StockLevel and StockLedger.
        Should only be used in maintenance/recovery scenarios.

        Unlike the read methods, this targets exactly ONE quant row, so `lot` is an
        exact key on both sides — `None` means the lot-less row and its lot-less ledger
        series (the same pinning `update_quantity` uses), not "every lot at the
        location". Rebuild a tracked product by calling this once per lot.

        Args:
            product_variant: ProductVariant record
            location: Location record
            lot: Optional Lot record — `None` addresses the lot-less row

        Returns:
            The updated/created StockLevel record
        """
        env = env_ctx.get()
        StockLedger = get_model("StockLedger")

        # Get the lot's (or the lot-less series') latest running balance.
        await product_variant.fetch_related("product")
        ledger_filters = {
            "product": product_variant.product,
            "location": location,
            "lot" if lot else "lot__isnull": lot if lot else True,
        }
        latest_entry = await StockLedger.filter(**ledger_filters).order_by("transaction_date DESC", "id DESC").first()
        ledger_qty = latest_entry.running_balance if latest_entry else 0

        # Update or create the one stock level for this exact key.
        stock_level = await cls._find_level(product_variant, location, lot)

        # This IS the sanctioned reconciliation of the projection against its ledger, so
        # tag the write past the ledger-managed guard rather than fabricating on-hand.
        if stock_level:
            await stock_level.with_ctx(_stock_ledger_write=True).update(quantity=ledger_qty)
            return stock_level
        elif ledger_qty != 0:
            return await cls.create(
                product_variant=product_variant,
                location=location,
                lot=lot,
                quantity=ledger_qty,
                ctx={"_stock_ledger_write": True},
            )
        return None

    async def rebuild_all_from_ledger(cls, location=None):
        """
        Rebuild all stock levels from StockLedger for a location (or all locations).

        WARNING: This is a heavy operation. Use only for recovery/migration.

        Args:
            location: Optional Location to limit rebuild scope

        Returns:
            Number of stock levels rebuilt
        """
        env = env_ctx.get()
        StockLedger = get_model("StockLedger")

        # Get all unique product/location/lot combinations from ledger
        ledger_filters = {}
        if location:
            ledger_filters["location"] = location

        # Get latest balances grouped by product/location/lot
        # This is a simplified approach - in production, you'd use raw SQL with window functions
        entries = (
            await StockLedger.filter(**ledger_filters)
            .order_by("product ASC", "location ASC", "lot ASC", "transaction_date DESC", "id DESC")
            .all()
        )

        # Track unique combinations and their latest balances
        seen = set()
        rebuilt = 0

        for entry in entries:
            key = (entry.product_id, entry.location_id, entry.lot_id)
            if key in seen:
                continue
            seen.add(key)

            # Get the product variant for this product
            await entry.fetch_related("product", "location", "lot")
            if not entry.product:
                continue

            ProductVariant = get_model("ProductVariant")
            # The ledger records the product template, not the variant, so a
            # multi-variant product's balance cannot be attributed to one variant.
            # Skip it rather than pinning the whole balance onto an arbitrary variant
            # — that would rewrite one variant's on-hand with another's stock.
            variants = await ProductVariant.filter(product=entry.product).all()
            if len(variants) != 1:
                continue
            variant = variants[0]

            # Update or create the one stock level for this exact key — a bare
            # `lot=None` would match any lot and rewrite a lotted row from the
            # lot-less balance.
            stock_level = await cls._find_level(variant, entry.location, entry.lot)

            # Sanctioned reconciliation of the projection against its ledger (see
            # `_assert_stock_ledger_managed`).
            if stock_level:
                if abs(stock_level.quantity - entry.running_balance) > 0.001:
                    await stock_level.with_ctx(_stock_ledger_write=True).update(quantity=entry.running_balance)
                    rebuilt += 1
            elif entry.running_balance != 0:
                await cls.create(
                    product_variant=variant,
                    location=entry.location,
                    lot=entry.lot,
                    quantity=entry.running_balance,
                    ctx={"_stock_ledger_write": True},
                )
                rebuilt += 1

        return rebuilt
