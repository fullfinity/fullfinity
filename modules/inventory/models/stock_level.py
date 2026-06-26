from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


async def _get_default_currency(instance):
    """Get currency from company for default value."""
    company = await get_user_company(instance)
    if company:
        await company.fetch_related("currency")
        return company.currency
    return None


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
    quantity = Float(default=0.0, precision="uom__rounding", description="Quantity on Hand")

    # Reserved quantity - computed from StockReservation records, never stored
    # This avoids sync issues that plague mutable reserved_quantity patterns
    reserved_quantity = Float(
        default=0.0,
        precision="uom__rounding",
        description="Reserved Quantity",
        calculate="compute_reserved_quantity",
        store=False,
    )

    # Cost tracking (for FIFO upgrade path)
    unit_cost = Monetary(
        default=0.0,
        description="Unit Cost",
        currency_field="currency",
        hint="Cost per unit for this stock level. Actual cost is computed from CostLayers.",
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
    )

    # Incoming/Outgoing quantities (from pending transfers)
    incoming_quantity = Float(
        default=0.0,
        precision="uom__rounding",
        description="Incoming",
        calculate="compute_incoming_quantity",
        store=False,
    )
    outgoing_quantity = Float(
        default=0.0,
        precision="uom__rounding",
        description="Outgoing",
        calculate="compute_outgoing_quantity",
        store=False,
    )

    async def get_default_currency(self):
        """Get currency from company."""
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            return company.currency
        return None

    @Model.calculate("quantity", "unit_cost")
    async def compute_total_value(self):
        for record in self:
            record.total_value = (record.quantity or 0) * (record.unit_cost or 0)

    @Model.calculate()
    async def compute_reserved_quantity(self):
        """
        Compute reserved quantity from StockReservation records.

        This is computed on-demand rather than stored, avoiding sync issues
        that can cause inventory discrepancies.
        """
        env = env_ctx.get()
        StockReservation = get_model("StockReservation")

        for record in self:
            # Sum quantity from active reservations for this stock level
            reserved = (
                await StockReservation.filter(stock_level=record, state__in=["Reserved", "Partially Consumed"]).sum(
                    "quantity"
                )
                or 0
            )

            # Subtract already consumed quantity
            consumed = (
                await StockReservation.filter(stock_level=record, state__in=["Reserved", "Partially Consumed"]).sum(
                    "quantity_consumed"
                )
                or 0
            )

            record.reserved_quantity = reserved - consumed

    @Model.calculate("quantity", "reserved_quantity")
    async def compute_available_quantity(self):
        for record in self:
            record.available_quantity = (record.quantity or 0) - (record.reserved_quantity or 0)

    @Model.validate("lot", "quantity")
    async def validate_serial_quantities(self):
        """Ensure serial-tracked lots never exceed quantity 1."""
        if not self.lot:
            return
        await self.fetch_related("lot")
        if self.lot.lot_type == "Serial":
            if (self.quantity or 0) > 1:
                raise UserError("Serial-tracked stock cannot have quantity greater than 1.")
            # Note: reserved_quantity validation is handled in StockReservation
            # since reserved_quantity is now computed from reservations

    async def compute_incoming_quantity(self):
        """Compute incoming quantity from pending receipts/transfers."""
        await self.fetch_related("location", "product_variant")
        env = env_ctx.get()
        TransferLine = get_model("TransferLine")

        # Sum planned_qty from confirmed transfer lines targeting this location
        incoming = await TransferLine.filter(
            product_variant=self.product_variant,
            dest_location=self.location,
            transfer__state__in=["Waiting", "Ready", "In Progress"],
            transfer__transfer_type__move_type__eq="Receipt",
        ).sum("planned_qty")

        self.incoming_quantity = incoming or 0

    async def compute_outgoing_quantity(self):
        """Compute outgoing quantity from pending deliveries/transfers."""
        await self.fetch_related("location", "product_variant")
        env = env_ctx.get()
        TransferLine = get_model("TransferLine")

        # Sum planned_qty from confirmed transfer lines sourcing from this location
        outgoing = await TransferLine.filter(
            product_variant=self.product_variant,
            source_location=self.location,
            transfer__state__in=["Waiting", "Ready", "In Progress"],
            transfer__transfer_type__move_type__in=["Delivery", "Internal"],
        ).sum("planned_qty")

        self.outgoing_quantity = outgoing or 0

    async def get_quantity(cls, product_variant, location, lot=None):
        """
        Get quantity for a product variant at a location.

        Args:
            product_variant: ProductVariant record (required - variant-centric)
            location: Location record
            lot: Optional Lot record for tracked products
        """
        filters = {"product_variant": product_variant, "location": location}
        if lot:
            filters["lot"] = lot

        stock_level = await cls.filter(**filters).first()
        return stock_level.quantity if stock_level else 0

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

    async def update_quantity(
        cls,
        product_variant,
        location,
        quantity_change,
        lot=None,
        owner=None,
        unit_cost=None,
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
            unit_cost: Optional unit cost for this stock level
            currency: Optional currency for the cost
            allow_negative: If False (default), raises error if resulting quantity < 0
            _internal: Set to True when called from Transfer._update_stock_levels() or
                      InventoryCount. External callers should not set this flag.

        Raises:
            UserError: If resulting quantity would be negative and allow_negative=False
            UserError: If serial-tracked lot would have quantity > 1
        """
        filters = {"product_variant": product_variant, "location": location}
        if lot:
            filters["lot"] = lot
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

        stock_level = await cls.filter(**filters).first()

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
                        f"Serial number '{lot.name}' cannot have quantity greater than 1. "
                        f"Current: {current_qty}, Change: {quantity_change}, Result: {new_qty}"
                    )

        if stock_level:
            new_qty = (stock_level.quantity or 0) + quantity_change

            # Validate non-negative stock unless explicitly allowed
            if not allow_negative and new_qty < 0:
                await product_variant.fetch_related("product")
                # name and complete_name are stored scalar fields, already loaded
                variant_name = product_variant.name or product_variant.product.name
                loc_name = location.complete_name or location.name
                raise UserError(
                    f"Insufficient stock for '{variant_name}' at '{loc_name}'. "
                    f"Available: {stock_level.quantity}, Requested: {-quantity_change}"
                )

            update_vals = {"quantity": new_qty}

            # Update cost if provided (for receipts)
            if unit_cost is not None:
                # For AVCO, we would recalculate weighted average here
                update_vals["unit_cost"] = unit_cost
            if currency is not None:
                update_vals["currency"] = currency

            await stock_level.update(**update_vals)
            return stock_level
        else:
            # Creating new stock level - validate initial quantity
            if not allow_negative and quantity_change < 0:
                await product_variant.fetch_related("product")
                # name and complete_name are stored scalar fields, already loaded
                variant_name = product_variant.name or product_variant.product.name
                loc_name = location.complete_name or location.name
                raise UserError(
                    f"Cannot create negative stock for '{variant_name}' at '{loc_name}'. Requested: {quantity_change}"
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
            if unit_cost is not None:
                create_vals["unit_cost"] = unit_cost
            if currency is not None:
                create_vals["currency"] = currency

            return await cls.create(**create_vals)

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

        return sum(max(0, (sl.quantity or 0) - (sl.reserved_quantity or 0)) for sl in stock_levels)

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

            available = max(0, (stock_level.quantity or 0) - (stock_level.reserved_quantity or 0))
            if available <= 0:
                continue

            to_reserve = min(available, remaining)
            result.append((stock_level, to_reserve))
            remaining -= to_reserve

        return result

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

        # Get stock level quantity
        filters = {"product_variant": product_variant, "location": location}
        if lot:
            filters["lot"] = lot
        stock_level = await cls.filter(**filters).first()
        stock_level_qty = stock_level.quantity if stock_level else 0

        # Get ledger balance
        await product_variant.fetch_related("product")
        ledger_filters = {
            "product": product_variant.product,
            "location": location,
        }
        if lot:
            ledger_filters["lot"] = lot

        # Get the latest ledger entry's running balance
        latest_entry = await StockLedger.filter(**ledger_filters).sort("transaction_date DESC", "id DESC").first()
        ledger_qty = latest_entry.running_balance if latest_entry else 0

        # Compare with tolerance for floating point
        matches = abs(stock_level_qty - ledger_qty) < 0.001

        return (matches, stock_level_qty, ledger_qty)

    async def rebuild_from_ledger(cls, product_variant, location, lot=None):
        """
        Rebuild stock level quantity from the StockLedger.

        This is a recovery method to fix any drift between StockLevel and StockLedger.
        Should only be used in maintenance/recovery scenarios.

        Args:
            product_variant: ProductVariant record
            location: Location record
            lot: Optional Lot record

        Returns:
            The updated/created StockLevel record
        """
        env = env_ctx.get()
        StockLedger = get_model("StockLedger")

        # Get ledger balance
        await product_variant.fetch_related("product")
        ledger_filters = {
            "product": product_variant.product,
            "location": location,
        }
        if lot:
            ledger_filters["lot"] = lot

        # Get the latest ledger entry's running balance
        latest_entry = await StockLedger.filter(**ledger_filters).sort("transaction_date DESC", "id DESC").first()
        ledger_qty = latest_entry.running_balance if latest_entry else 0

        # Update or create stock level
        filters = {"product_variant": product_variant, "location": location}
        if lot:
            filters["lot"] = lot

        stock_level = await cls.filter(**filters).first()

        if stock_level:
            await stock_level.update(quantity=ledger_qty)
            return stock_level
        elif ledger_qty != 0:
            return await cls.create(
                product_variant=product_variant,
                location=location,
                lot=lot,
                quantity=ledger_qty,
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
            .sort("product ASC", "location ASC", "lot ASC", "transaction_date DESC", "id DESC")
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
            # Get the default variant for the product
            variant = await ProductVariant.filter(product=entry.product).first()
            if not variant:
                continue

            # Update or create stock level
            filters = {
                "product_variant": variant,
                "location": entry.location,
            }
            if entry.lot:
                filters["lot"] = entry.lot

            stock_level = await cls.filter(**filters).first()

            if stock_level:
                if abs(stock_level.quantity - entry.running_balance) > 0.001:
                    await stock_level.update(quantity=entry.running_balance)
                    rebuilt += 1
            elif entry.running_balance != 0:
                await cls.create(
                    product_variant=variant,
                    location=entry.location,
                    lot=entry.lot,
                    quantity=entry.running_balance,
                )
                rebuilt += 1

        return rebuilt
