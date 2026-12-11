# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.action_builder import get_action
from datetime import datetime

from ._procurement import RESERVATION_ORDER


class StockReservation(Model):
    """
    Stock reservation - reserves stock quantities for specific documents.

    Reservations are created when outbound transfers are confirmed, linking
    specific stock_level quantities to the transfer. This prevents double-booking
    of stock across multiple orders.

    IMPORTANT: StockLevel.reserved_quantity is COMPUTED from StockReservation records,
    not stored. This avoids sync issues that can cause inventory discrepancies
    (a common reservation-accounting pitfall). The StockLevel model computes reserved_quantity by
    summing active reservations linked to it.

    This means:
    - Creating a StockReservation automatically increases StockLevel.reserved_quantity
    - Consuming/releasing a StockReservation automatically adjusts it
    - No manual stock_level.reserved_quantity updates needed
    """

    _verbose_name = "Stock Reservation"
    _name_field = "product_variant"
    _order_by = ["created_date DESC"]
    # A system-kept ledger row: transfers, sales and manufacturing create, consume, re-peg
    # and release it, always as elevated bookkeeping, and no user edits it. Its transfer
    # carries the freeze. Nothing locks here.
    _controlled_edits = []
    # Composite indexes for polymorphic lookups and common query patterns
    _composite_indexes = [
        ("origin_line_model", "origin_line_id"),  # Fast lookup by source line
        ("origin_model", "origin_id"),  # Fast lookup by source document
        ("product_variant", "location", "lot"),  # Matching stock_level structure
    ]

    # Core fields
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="reservations",
        required=True,
        description="Product",
        on_delete="CASCADE",
        filter="Q(track_inventory=True)",
    )
    product = ManyToOne(
        "Product",
        related_name="reservations",
        description="Product Template",
        on_delete="CASCADE",
        related_field="product_variant__product",
        store=False,
    )
    location = ManyToOne(
        "Location",
        related_name="reservations",
        required=True,
        description="Location",
        on_delete="CASCADE",
        filter="Q(location_type='Storage')",
    )
    lot = ManyToOne(
        "Lot",
        related_name="reservations",
        description="Lot/Serial",
        on_delete="CASCADE",
    )
    owner = ManyToOne(
        "Contact",
        related_name="reservations_owner",
        description="Owner",
        on_delete="SET NULL",
    )

    # Quantity
    quantity = Float(
        default=0.0,
        precision=3,
        description="Reserved Quantity",
        required=True,
        suffix_field="uom",
    )

    # State tracking
    state = Selection(
        choices=["Reserved", "Partially Consumed", "Consumed", "Released"],
        default="Reserved",
        max_length=20,
        description="Status",
    )
    quantity_consumed = Float(
        default=0.0,
        precision=3,
        description="Consumed Quantity",
        hint="Quantity already consumed/validated from this reservation",
        suffix_field="uom",
    )
    priority = Integer(
        default=0,
        description="Priority",
        hint="Reservation priority from the source record.",
    )

    # Source document - generic reference allowing different models to reserve stock
    origin_model = Char(
        max_length=100,
        description="Origin Model",
        hint="Model name of the source record (e.g., Transfer, SaleOrder)",
    )
    origin_id = Integer(
        nullable=True,
        description="Origin ID",
        hint="Record ID of the source record",
    )
    origin_line_model = Char(
        max_length=100,
        description="Origin Line Model",
        hint="Model name of the source line (e.g., TransferLine)",
    )
    origin_line_id = Integer(
        nullable=True,
        description="Origin Line ID",
        hint="Record ID of the source line",
    )

    # Convenience field for display
    origin_reference = Char(
        max_length=255,
        description="Origin Reference",
        hint="Human-readable reference to the source record",
    )

    # Linked stock level (for direct stock level updates).
    #
    # SET NULL, not CASCADE: the quant row is a projection that gets pruned once it is
    # empty and can no longer hold stock (StockLevel.prune_dead_levels, after a tracking
    # change), while a Consumed/Released reservation is history a user still reads on the
    # Reservations screen — what was promised, to which document, from which location.
    # Losing that history to clean up an empty row would be the worse trade. Live
    # reservations never reach this: a level carrying one is never pruned.
    stock_level = ManyToOne(
        "StockLevel",
        related_name="reservations",
        description="Stock Level",
        on_delete="SET NULL",
        hint="The stock level this reservation is linked to",
    )

    # Company scoping for multi-company data isolation
    company = ManyToOne(
        "Company",
        related_name="reservations",
        description="Company",
        related_field="location__warehouse__company",
        on_delete="CASCADE",
    )

    # Timestamps
    reserved_date = Datetime(
        description="Reserved Date",
        default=lambda self: utc_now(),
    )
    consumed_date = Datetime(
        description="Consumed Date",
        hint="When the reservation was fully consumed",
    )

    # Computed: remaining quantity
    quantity_remaining = Float(
        default=0.0,
        precision=3,
        description="Remaining Quantity",
        calculate="compute_remaining",
        store=False,
        suffix_field="uom",
    )
    # Unit the quantities on this record are measured in — derived from the product so
    # an amount is never shown as a bare number in a unit the reader has to guess.
    uom = ManyToOne(
        "UoM",
        related_name="stock_reservations",
        description="Unit of Measure",
        related_field="product_variant__uom",
        store=False,
        on_delete="SET NULL",
    )

    @Model.calculate("quantity", "quantity_consumed")
    async def compute_remaining(self):
        for record in self:
            record.quantity_remaining = max(0, record.quantity - record.quantity_consumed)

    async def create(cls, records):
        """
        Create reservation records.

        StockLevel.reserved_quantity is automatically computed from StockReservation
        records, so we don't need to update it here. We just validate that
        sufficient stock is available.
        """
        env = env_ctx.get()
        StockLevel = get_model("StockLevel")

        # Validate all reservations before creating any. `records` are create dicts,
        # so the values are read with .get() — and a relation may arrive as either a
        # record or a bare id, both of which callers legitimately pass.
        for record in records:
            stock_level = record.get("stock_level")
            quantity = record.get("quantity") or 0

            if stock_level:
                stock_level_id = stock_level if isinstance(stock_level, int) else stock_level.id
                stock_level_record = await StockLevel.filter(id=stock_level_id).skip_calculated_fields().first()
                if not stock_level_record:
                    raise UserError("Stock level no longer exists")

                # Compute available (stock_level.reserved_quantity is computed from reservations)
                await stock_level_record.compute_reserved_quantity()
                available = stock_level_record.quantity - stock_level_record.reserved_quantity
                if available < quantity:
                    raise UserError(
                        t(
                            "Insufficient available quantity. Requested: {requested}, Available: {available}",
                            requested=quantity,
                            available=available,
                        )
                    )

        # Create all reservations - stock_level.reserved_quantity will be computed on next access
        return await super().create(records)

    async def consume(self, quantity):
        """
        Consume a quantity from this reservation.

        Called when validating a transfer to mark reserved stock as consumed.
        StockLevel.reserved_quantity is automatically recomputed (it's derived from
        reservation records, accounting for quantity_consumed).

        Args:
            quantity: Amount to consume (cannot exceed remaining)
        """
        remaining = (self.quantity) - (self.quantity_consumed)
        if quantity > remaining:
            raise UserError(
                t(
                    "Cannot consume {quantity} - only {remaining} remaining in reservation.",
                    quantity=quantity,
                    remaining=remaining,
                )
            )

        # Update consumed quantity
        new_consumed = (self.quantity_consumed) + quantity

        # Determine new state
        if new_consumed >= self.quantity:
            new_state = "Consumed"
            consumed_date = utc_now()
        elif new_consumed > 0:
            new_state = "Partially Consumed"
            consumed_date = None
        else:
            new_state = "Reserved"
            consumed_date = None

        # System bookkeeping: consuming a reservation is a consequence of validating a
        # transfer (inventory_user) or a cross-module confirmation (sales/purchase/MO
        # users with no inventory ACLs). StockReservation write is manager-only, so
        # elevate — as with reserve_stock — instead of granting these actors write.
        with elevate():
            await self.update(
                quantity_consumed=new_consumed,
                state=new_state,
                consumed_date=consumed_date,
            )
        # StockLevel.reserved_quantity will be recomputed on next access

    async def release(self):
        """
        Release this reservation (cancel/unreserve).

        Called when a transfer is cancelled or when manually unreserving stock.
        The remaining quantity automatically becomes available again since
        StockLevel.reserved_quantity is computed from active reservations.
        """
        if self.state in ["Consumed", "Released"]:
            raise UserError("Cannot release a consumed or already released reservation.")

        # System bookkeeping funnel: unreserve/backorder/cancel/transfer-plan re-explode
        # and cross-module SO-line edits all route through here, driven by inventory_user
        # AND sales_user (no inventory ACL). StockReservation write is manager-only, so
        # elevate the release rather than granting every actor write.
        with elevate():
            await self.update(state="Released")
        # StockLevel.reserved_quantity will be recomputed on next access
        # (Released reservations are excluded from the computation)

    async def delete(cls, records):
        """Override delete to release reservation first."""
        for record in records:
            if record.state == "Reserved":
                await record.release()
        return await super().delete(records)

    async def pickable_stock_levels(cls, product_variant, location, lot=None, owner=None):
        """The stock levels a pick from ``location`` may actually draw on.

        Reservation's own candidate scan, lifted out so that anything OFFERING a pick asks
        the same question the pick itself will answer. The lot picker on a transfer line is
        the case that forced it: it used to scope its options by product alone, so it listed
        every lot ever created — empty ones, ones in another warehouse, ones on hold — and
        the save then refused most of them. Two scans would have drifted the same way again.

        The scope, in order: the location's own subtree by materialised id path (a "WH/Stock"
        pick legitimately reaches the shelf bins under it), the warehouse's company (name
        paths are not unique across companies), the owner (consignment stock belongs to
        whoever consigned it, and company-owned stock is the ``owner IS NULL`` rows), lots
        that are neither On Hold nor Recalled, and — for a tracked product — lots at all
        (stock received before tracking was switched on is on hand yet unpickable).

        Returns ``(levels, company)``. Each level holds its stored fields, its lot and
        location, and ``reserved_quantity`` (computed for all of them in one query), so a
        caller weighs ``quantity - reserved_quantity``; no other derived field is computed
        (await one if it is needed). ``company`` is the scope the read ran
        under, which a reservation created from these levels must be stamped with.
        """
        StockLevel = get_model("StockLevel")
        Location = get_model("Location")

        # Get warehouse for company scoping
        await location.fetch_related("warehouse")
        warehouse = location.warehouse
        company = None

        if warehouse:
            await warehouse.fetch_related("company")
            company = warehouse.company

        # The company resolved above is what scopes both reads below. It has to be
        # explicit: reservation runs from a transfer button AND from sale-order
        # confirmation, and the ambient company filter is inert wherever there is no
        # user (a cron, a background confirmation), so nothing else constrains these.
        company_filter = {"company__id__eq": company.id} if company else {}

        # Search this location + all child locations (hierarchical), keyed on the
        # materialised ID path so a subtree is a subtree by structure rather than by
        # what its levels happen to be called.
        #
        # The company predicate stays. It was added because NAME paths are not unique
        # across companies — every company running a warehouse has a "WH/Stock", so the
        # old prefix match reached another company's storage locations, whose stock
        # could then be reserved against this company's transfer. Ids cannot collide
        # that way, but the predicate is still the correct scope to state.
        child_locations = await Location.filter(
            await child_of(Location, location),
            location_type="Storage",
            **company_filter,
        ).all()
        location_ids = [loc.id for loc in child_locations] if child_locations else [location.id]

        # Build stock_level filter - search location and all its children
        filters = {
            "product_variant": product_variant,
            "location__id__in": location_ids,
            **company_filter,
        }
        if lot:
            filters["lot"] = lot
        if owner:
            filters["owner"] = owner
        else:
            filters["owner__isnull"] = True

        # Prefetch lots and locations for strategy and reservation creation
        # Stored fields only: the one derived figure this needs, the reserved quantity, is
        # computed below for the whole set in one query. A full read computed every derived
        # field of every level (unit cost, value, incoming, outgoing) — once per line confirmed.
        stock_levels = await (
            StockLevel.filter(**filters).prefetch_related("lot", "location").order_by("id ASC")
            .skip_calculated_fields().all()
        )

        # Skip stock levels whose lot is On Hold or Recalled — they are not available for picking
        stock_levels = [sl for sl in stock_levels if not sl.lot or sl.lot.lot_state not in ("On Hold", "Recalled")]

        # For lot/serial tracked products, skip stock levels without lots
        # (can happen if tracking was enabled after stock was received)
        await product_variant.fetch_related("product")
        if product_variant.product.tracking in ["Lot", "Serial"]:
            stock_levels = [sl for sl in stock_levels if sl.lot]

        # reserved_quantity is a computed field — one grouped query for every level.
        if stock_levels:
            await StockLevel.compute_reserved_quantity(RecordList(stock_levels))

        return stock_levels, company

    async def reserve_stock(
        cls,
        product_variant,
        location,
        quantity,
        lot=None,
        owner=None,
        origin_model=None,
        origin_id=None,
        origin_line_model=None,
        origin_line_id=None,
        origin_reference=None,
        allow_partial=False,
        priority=0,
    ):
        """
        Reserve stock for a document.

        Finds available stock levels and creates reservations against them.
        Searches the specified location AND all its child locations (hierarchical).
        For example, if location is WH/Stock, it will also search WH/Stock/Shelf-A,
        WH/Stock/Shelf-B, etc. This matches expected reservation behavior.

        StockLevel.reserved_quantity is computed from reservations, so we don't
        need to update it explicitly.

        Args:
            product_variant: ProductVariant to reserve
            location: Location to reserve from (searches this + children)
            quantity: Quantity to reserve
            lot: Optional Lot for tracked products
            origin_*: Source document references
            origin_reference: Human-readable reference
            allow_partial: If True, reserve what's available even if less than requested
            priority: Reservation priority

        Returns:
            List of created StockReservation records

        Raises:
            UserError: If insufficient available quantity and allow_partial=False
        """
        # Reserving stock writes StockReservation rows and recomputes StockLevel
        # reserved quantities — system bookkeeping triggered by higher-level actions
        # (sale/purchase/MO confirmation, transfer reserve) whose actors (sales/
        # purchase/mrp users) hold no inventory-ledger ACLs. Run as a system op.
        with elevate():
            stock_levels, company = await cls.pickable_stock_levels(
                product_variant, location, lot=lot, owner=owner
            )

            strategy = location.removal_strategy or "FIFO"

            if strategy == "LIFO":
                stock_levels = list(reversed(stock_levels))
            elif strategy == "Closest":
                # Reserve from whichever bin the picker reaches first. Without this the
                # order is by id — the bin that happened to be stocked first — so a picker
                # could be sent across the warehouse for goods also sitting by the door.
                # The pick-path optimiser can only sequence the bins reservation chose, so
                # proximity has to be decided here to have any effect on walking distance.
                stock_levels = sorted(
                    stock_levels,
                    key=lambda sl: sl.location.traversal_key() if sl.location else (2, 0, 0, 0),
                )
            elif strategy == "FEFO":
                # Lots are already prefetched, no N+1 query needed
                def key(sl):
                    lot = sl.lot
                    if lot:
                        return lot.removal_date or lot.expiration_date or sl.id
                    return sl.id

                stock_levels = sorted(stock_levels, key=key)

            # Take the stock levels FOR UPDATE before reading what is free on them, in id order
            # so two reservations never lock in opposite orders. Two orders for the last unit
            # used to read it free at the same moment and both reserve it; the second now waits
            # here until the first commits, and then counts its reservation. Only reservations
            # of the same stock wait on each other. The on-hand figure is read from the locked
            # rows — what this transaction decides on is what is there, not what was loaded.
            on_hand = {}
            if stock_levels:
                StockLevel = get_model("StockLevel")
                locked = await StockLevel.filter(
                    id__in=sorted(sl.id for sl in stock_levels)
                ).order_by("id ASC").select_for_update().skip_calculated_fields().all()
                on_hand = {row.id: row.quantity for row in locked}
                # Read once, under the lock: from here on only this loop reserves against
                # these levels, and it reserves against each at most once.
                await StockLevel.compute_reserved_quantity(RecordList(stock_levels))

            def free(sl):
                return max(0, on_hand.get(sl.id, sl.quantity) - sl.reserved_quantity)

            # Check total available
            total_available = sum(free(sl) for sl in stock_levels)

            if total_available < quantity:
                if not allow_partial:
                    raise UserError(
                        t(
                            "Insufficient stock: {quantity} requested but only {available} available "
                            "for {variant} at {location}.",
                            quantity=quantity,
                            available=total_available,
                            variant=product_variant.name,
                            location=location.complete_name or location.name,
                        )
                    )
                if total_available <= 0:
                    return []
                quantity = total_available

            # Create reservations against stock levels
            # StockLevel.reserved_quantity will be recomputed after each reservation is created
            reservations = []
            remaining_to_reserve = quantity

            for sl in stock_levels:
                if remaining_to_reserve <= 0:
                    break

                available = free(sl)
                if available <= 0:
                    continue

                # Reserve what we can from this stock level
                to_reserve = min(available, remaining_to_reserve)

                # Create reservation record - use the stock level's actual location since
                # we now search across all warehouse storage locations
                reservation = await super(StockReservation, cls).create(
                    product_variant=product_variant,
                    location=sl.location,  # Use stock level's location, not the requested one
                    lot=sl.lot or lot,  # Use stock level's lot if available
                    owner=owner,
                    quantity=to_reserve,
                    stock_level=sl,
                    company=company,
                    origin_model=origin_model,
                    origin_id=origin_id,
                    origin_line_model=origin_line_model,
                    origin_line_id=origin_line_id,
                    origin_reference=origin_reference,
                    priority=priority,
                )
                reservations.append(reservation)
                remaining_to_reserve -= to_reserve

        return reservations

    async def get_available_quantity(cls, product_variant, location, lot=None):
        """
        Get available (unreserved) quantity for a product at a location.

        Args:
            product_variant: ProductVariant to check
            location: Location to check
            lot: Optional Lot for tracked products

        Returns:
            Available quantity (on_hand - reserved)
        """
        env = env_ctx.get()
        StockLevel = get_model("StockLevel")

        filters = {
            "product_variant": product_variant,
            "location": location,
        }
        if lot:
            filters["lot"] = lot

        stock_levels = await StockLevel.filter(**filters).all()

        return sum(max(0, sl.quantity - sl.reserved_quantity) for sl in stock_levels)

    async def release_for_document(cls, origin_model, origin_id):
        """
        Release all reservations for a specific document.

        Called when cancelling a transfer or order.

        Args:
            origin_model: Model name (e.g., "Transfer")
            origin_id: Record ID
        """
        reservations = await cls.filter(
            origin_model=origin_model,
            origin_id=origin_id,
            state__in=["Reserved", "Partially Consumed"],
        ).all()

        for reservation in reservations:
            await reservation.release()

    async def get_reserved_quantity_for_stock_level(cls, stock_level):
        """
        Get the computed reserved quantity for a stock level.

        This is now a helper method since StockLevel.reserved_quantity is computed.
        Useful for debugging or when you need the value without fetching the stock level.

        Args:
            stock_level: StockLevel record

        Returns:
            The reserved quantity (sum of active reservations minus consumed)
        """
        # Sum all active reservations for this stock level
        sum_reservations = (
            await cls.filter(
                stock_level=stock_level,
                state__in=["Reserved", "Partially Consumed"],
            ).sum("quantity")
            or 0
        )

        # Subtract consumed quantities
        sum_consumed = (
            await cls.filter(
                stock_level=stock_level,
                state__in=["Reserved", "Partially Consumed"],
            ).sum("quantity_consumed")
            or 0
        )

        return max(0, sum_reservations - sum_consumed)

    async def reconcile_stock_level(cls, stock_level):
        """Release reservations no longer backed by physical stock at this level, then
        re-plan the documents that held them against what is still on hand.

        A reservation can outlive the stock it points to: if a move drives on-hand
        below the quantity reserved against this level (only possible for
        negative-stock-enabled products — strict products are blocked at consumption
        in StockLevel.update_quantity), the excess reservations become unbacked
        promises. Release them (lowest priority / newest first, so the oldest and
        highest-priority holds survive), drop their now-empty transfer lines, and flip
        the affected transfers back to Waiting so the UI stops advertising a "Reserved"
        badge that can no longer be honoured.

        Idempotent — a no-op when the reserved quantity already fits within on-hand.
        """
        await stock_level.compute_reserved_quantity()
        on_hand = max(0, stock_level.quantity)
        reserved = stock_level.reserved_quantity
        if reserved <= on_hand:
            return

        TransferLine = get_model("TransferLine")
        Transfer = get_model("Transfer")

        reservations = list(await cls.filter(
            stock_level=stock_level,
            state__in=["Reserved", "Partially Consumed"],
        ).all())
        # Who gives stock back first is the mirror image of who gets it first: the
        # transfer that would be served LAST releases first. Ranked by the transfers
        # themselves, through the one ordering (a reservation has no needed-by date).
        holder_ids = sorted({r.origin_id for r in reservations if r.origin_model == "Transfer" and r.origin_id})
        served_first = [
            t.id for t in await Transfer.filter(id__in=holder_ids).order_by(*RESERVATION_ORDER).with_fields("id").all()
        ] if holder_ids else []
        rank = {transfer_id: i for i, transfer_id in enumerate(served_first)}
        reservations.sort(key=lambda r: (-rank.get(r.origin_id, len(rank)) if r.origin_model == "Transfer" else 1, -r.id))

        affected_transfer_ids = set()
        for reservation in reservations:
            if reserved <= on_hand:
                break
            net = reservation.quantity - reservation.quantity_consumed
            if net <= 0:
                continue

            await reservation.release()
            reserved -= net

            # Remove the unbacked transfer line(s) so the demand re-explodes cleanly
            # on the next reservation attempt, and remember the transfer to re-evaluate.
            if reservation.origin_model == "Transfer" and reservation.origin_id:
                lines = await TransferLine.filter(reservation=reservation).all()
                if lines:
                    await TransferLine.delete(lines)
                affected_transfer_ids.add(reservation.origin_id)

        # Re-plan each affected transfer against what is still on hand. A reservation is
        # released whole, so on its own this would leave a delivery holding nothing when it
        # lost one unit of three (a till selling what was on the shelf took the third):
        # reserving again takes back exactly what is left, and its state then reflects that
        # — Ready on what it still holds, Waiting only when nothing is.
        for transfer in await Transfer.filter(id__in=sorted(affected_transfer_ids)).order_by(*RESERVATION_ORDER).all():
            transfer_id = transfer.id
            if transfer.state in ["Waiting", "Ready"]:
                await transfer.reserve_available_stock()
                transfer = await Transfer.filter(id=transfer_id).first()
                await transfer._check_availability()
                await transfer.save()

    async def action_view_origin(self):
        """Navigate to the source document holding this reservation."""
        if not self.origin_model or not self.origin_id:
            raise UserError("No source record linked to this reservation.")
        return await get_action(
            model=self.origin_model,
            record_id=self.origin_id,
        )
