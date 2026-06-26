from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.core.models.action_builder import get_action
from datetime import datetime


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
    _order_by = ["created_date DESC"]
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
    )
    priority = Integer(
        default=0,
        description="Priority",
        hint="Reservation priority from the source document.",
    )

    # Source document - generic reference allowing different models to reserve stock
    origin_model = Char(
        max_length=100,
        description="Origin Model",
        hint="Model name of the source document (e.g., Transfer, SaleOrder)",
    )
    origin_id = Integer(
        description="Origin ID",
        hint="Record ID of the source document",
    )
    origin_line_model = Char(
        max_length=100,
        description="Origin Line Model",
        hint="Model name of the source line (e.g., TransferLine)",
    )
    origin_line_id = Integer(
        description="Origin Line ID",
        hint="Record ID of the source line",
    )

    # Convenience field for display
    origin_reference = Char(
        max_length=255,
        description="Origin Reference",
        hint="Human-readable reference to the source document",
    )

    # Linked stock level (for direct stock level updates)
    stock_level = ManyToOne(
        "StockLevel",
        related_name="reservations",
        description="Stock Level",
        on_delete="CASCADE",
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
        default=lambda self: datetime.now(),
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
    )

    @Model.calculate("quantity", "quantity_consumed")
    async def compute_remaining(self):
        for record in self:
            record.quantity_remaining = max(0, (record.quantity or 0) - (record.quantity_consumed or 0))

    async def create(cls, records):
        """
        Create reservation records.

        StockLevel.reserved_quantity is automatically computed from StockReservation
        records, so we don't need to update it here. We just validate that
        sufficient stock is available.
        """
        env = env_ctx.get()
        StockLevel = get_model("StockLevel")

        # Validate all reservations before creating any
        for record in records:
            stock_level = record.stock_level
            quantity = record.quantity or 0

            if stock_level:
                stock_level_record = await StockLevel.filter(id=stock_level.id).first()
                if not stock_level_record:
                    raise UserError("Stock level no longer exists")

                # Compute available (stock_level.reserved_quantity is computed from reservations)
                await stock_level_record.compute_reserved_quantity()
                available = (stock_level_record.quantity or 0) - (stock_level_record.reserved_quantity or 0)
                if available < quantity:
                    raise UserError(f"Insufficient available quantity. Requested: {quantity}, Available: {available}")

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
        remaining = (self.quantity or 0) - (self.quantity_consumed or 0)
        if quantity > remaining:
            raise UserError(f"Cannot consume {quantity} - only {remaining} remaining in reservation.")

        # Update consumed quantity
        new_consumed = (self.quantity_consumed or 0) + quantity

        # Determine new state
        if new_consumed >= self.quantity:
            new_state = "Consumed"
            consumed_date = datetime.now()
        elif new_consumed > 0:
            new_state = "Partially Consumed"
            consumed_date = None
        else:
            new_state = "Reserved"
            consumed_date = None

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

        await self.update(state="Released")
        # StockLevel.reserved_quantity will be recomputed on next access
        # (Released reservations are excluded from the computation)

    async def delete(cls, records):
        """Override delete to release reservation first."""
        for record in records:
            if record.state == "Reserved":
                await record.release()
        return await super().delete(records)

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
        env = env_ctx.get()
        StockLevel = get_model("StockLevel")
        Location = get_model("Location")

        # Get warehouse for company scoping
        await location.fetch_related("warehouse")
        warehouse = location.warehouse
        company = None

        if warehouse:
            await warehouse.fetch_related("company")
            company = warehouse.company

        # Search this location + all child locations (hierarchical)
        # Uses complete_name path matching: WH/Stock matches WH/Stock, WH/Stock/Shelf-A, etc.
        location_path = location.complete_name or location.name
        child_locations = await Location.filter(
            complete_name__startswith=location_path,
            location_type="Storage",
        ).all()
        location_ids = [loc.id for loc in child_locations] if child_locations else [location.id]

        # Build stock_level filter - search location and all its children
        filters = {
            "product_variant": product_variant,
            "location__id__in": location_ids,
        }
        if lot:
            filters["lot"] = lot
        if owner:
            filters["owner"] = owner
        else:
            filters["owner__isnull"] = True

        # Prefetch lots and locations for strategy and reservation creation
        stock_levels = await StockLevel.filter(**filters).prefetch_related("lot", "location").order_by("id ASC").all()

        # Skip stock levels whose lot is On Hold or Recalled — they are not available for picking
        stock_levels = [sl for sl in stock_levels if not sl.lot or sl.lot.lot_state not in ("On Hold", "Recalled")]

        # For lot/serial tracked products, skip stock levels without lots
        # (can happen if tracking was enabled after stock was received)
        await product_variant.fetch_related("product")
        if product_variant.product.tracking in ["Lot", "Serial"]:
            stock_levels = [sl for sl in stock_levels if sl.lot]

        # Compute reserved_quantity for each stock_level (it's a computed field)
        for sl in stock_levels:
            await sl.compute_reserved_quantity()

        strategy = location.removal_strategy or "FIFO"

        if strategy == "LIFO":
            stock_levels = list(reversed(stock_levels))
        elif strategy == "FEFO":
            # Lots are already prefetched, no N+1 query needed
            def key(sl):
                lot = sl.lot
                if lot:
                    return lot.removal_date or lot.expiration_date or sl.id
                return sl.id

            stock_levels = sorted(stock_levels, key=key)

        # Check total available
        total_available = sum(max(0, (sl.quantity or 0) - (sl.reserved_quantity or 0)) for sl in stock_levels)

        if total_available < quantity:
            if not allow_partial:
                raise UserError(
                    f"Insufficient stock: {quantity} requested but only {total_available} available "
                    f"for {product_variant.name} at {location.complete_name or location.name}."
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

            # Recompute available (may have changed if we just created a reservation)
            await sl.compute_reserved_quantity()
            available = max(0, (sl.quantity or 0) - (sl.reserved_quantity or 0))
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

        return sum(max(0, (sl.quantity or 0) - (sl.reserved_quantity or 0)) for sl in stock_levels)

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

    async def action_view_origin(self):
        """Navigate to the source document holding this reservation."""
        if not self.origin_model or not self.origin_id:
            raise UserError("No source document linked to this reservation.")
        return await get_action(
            model=self.origin_model,
            record_id=self.origin_id,
        )
