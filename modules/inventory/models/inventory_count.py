# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from datetime import datetime


class InventoryCount(Model):
    _verbose_name = "Inventory Count"
    _collaborate = True
    _track = True
    _order_by = ["scheduled_date DESC", "name DESC"]
    _controlled_edits = [{
        "exclusions": ["state", "lines", "start_date", "end_date"],
        "condition": "Q(state__neq='Draft')",
    }]

    company = ManyToOne(
        "Company",
        related_name="inventory_counts",
        description="Company",
        on_delete="SET NULL",
        related_field="location__warehouse__company",
    )
    # Derived, not defaulted. A count belongs to the company that owns the location being
    # counted — the same rule StockLevel, StockLedger and StockReservation already use.
    # Defaulting to the creating user's company let a user whose default is company A start
    # a count in company B's warehouse and have it belong to A, so the count sheet and the
    # stock it adjusts disagreed about whose inventory it was.
    name = Char(
        max_length=100,
        description="Reference",
        required=True,
        hint="A descriptive name for this count (e.g. 'Q3 Warehouse A Cycle Count').",
    )
    count_type = Selection(
        choices=["Full", "Partial", "Cycle"],
        default="Partial",
        max_length=20,
        description="Count Type",
        hint="Full: entire location.\nPartial: specific products.\nCycle: scheduled subset.",
    )
    state = Selection(
        choices=["Draft", "In Progress", "Done", "Cancelled"],
        default="Draft",
        max_length=30,
        description="Status",
    )
    freeze_stock = Boolean(
        default=False,
        description="Freeze Stock",
        hint="Prevent transfers from using this location while count is active.",
    )
    location = ManyToOne(
        "Location",
        related_name="inventory_counts",
        required=True,
        description="Location",
        on_delete="RESTRICT",
        default=lambda self: self.get_default_location(),
        filter="Q(location_type='Storage')",
    )

    # Filters
    product_filter = Selection(
        choices=["All", "Specific Categories", "Specific Products"],
        default="All",
        max_length=20,
        description="Product Filter",
    )
    count_by_lot = Boolean(
        default=False,
        description="Count by Lot",
        hint="Split count lines per lot/serial.",
    )
    count_by_owner = Boolean(
        default=False,
        description="Count by Owner",
        hint="Split count lines per owner for consignment stock.",
    )
    count_by_package = Boolean(
        default=False,
        description="Count by Package",
        hint="Split count lines per package.",
    )
    include_zero_stock = Boolean(
        default=True,
        description="Include Zero Stock",
        hint="Include products with no current stock at this location.",
    )
    default_current_stock = Boolean(
        default=False,
        description="Default to Current Stock",
        hint="Pre-fill each line's counted quantity with the current on-hand "
        "quantity at this location instead of zero.",
    )
    categories = ManyToMany(
        "ProductCategory",
        through="FkInventoryCountCategory",
        related_name="inventory_counts",
        description="Specific Categories",
        hint="Only count products in these categories.",
    )
    products = ManyToMany(
        "Product",
        through="FkInventoryCountProduct",
        related_name="inventory_counts",
        description="Specific Products",
        hint="Only count these products.",
        filter="Q(track_inventory=True) & (Q(company=company) | Q(company__isnull=True))",
    )

    # Dates
    scheduled_date = Date(
        description="Scheduled Date",
        required=True,
        default=lambda self: company_today(),
    )
    start_date = Datetime(description="Start Date")
    end_date = Datetime(description="End Date")

    # Assignment
    assigned_to = ManyToOne(
        "User",
        related_name="assigned_inventory_counts",
        description="Assigned To",
        on_delete="RESTRICT",
        required=True,
        default=lambda self: get_current_user(self),
        filter="Q(groups__identifier='core_internal')",
    )

    # Lines
    lines = OneToMany(
        related_model="InventoryCountLine",
        related_name="inventory_count",
        description="Count Lines",
    )

    # Computed
    line_count = Integer(
        default=0,
        calculate="compute_line_count",
        store=False,
        description="Lines",
    )
    discrepancy_count = Integer(
        default=0,
        calculate="compute_discrepancy_count",
        store=False,
        description="Discrepancies",
    )

    async def get_default_location(self):
        """Get the default location (stock location of default warehouse)."""
        env = env_ctx.get()
        company = await get_user_company(self)
        if company:
            warehouse = await get_model("Warehouse").main_for_company(company.id)
            if warehouse:
                await warehouse.fetch_related("location_stock")
                return warehouse.location_stock
        return None

    async def compute_line_count(self):
        """Count total lines using database aggregation."""
        env = env_ctx.get()
        InventoryCountLine = get_model("InventoryCountLine")
        for record in self:
            record.line_count = await InventoryCountLine.filter(inventory_count=record).count()

    async def compute_discrepancy_count(self):
        """Count lines with discrepancies.

        Fetches lines and counts those where counted differs from expected.
        Since difference is a computed field, we need to evaluate it.
        """
        env = env_ctx.get()
        InventoryCountLine = get_model("InventoryCountLine")
        for record in self:
            lines = await InventoryCountLine.filter(inventory_count=record).all()
            record.discrepancy_count = sum(
                1 for line in lines if abs(line.counted_qty - line.expected_qty) > 0.001
            )

    async def action_start(self):
        """Start the inventory count."""
        if self.state != "Draft":
            raise UserError("Only draft inventory counts can be started.")

        # Populate lines based on filter
        await self._populate_lines()

        self.state = "In Progress"
        self.start_date = utc_now()
        await self.save()

    async def is_location_frozen(cls, location):
        """Check if a location is frozen by an active count."""
        if not location:
            return False
        return location.id in await cls.frozen_location_ids([location.id])

    async def frozen_location_ids(cls, location_ids):
        """The ids among `location_ids` that an active count has frozen — one query for all."""
        wanted = {location_id for location_id in location_ids if location_id}
        if not wanted:
            return set()
        rows = await cls.filter(
            location__in=sorted(wanted), freeze_stock=True, state="In Progress",
        ).values("location").all()
        return {row["location"] for row in rows}

    async def _populate_lines(self):
        """Populate count lines from current stock and optionally all products.

        Behavior depends on settings:
        - include_zero_stock=True: Include all matching products, even those with 0 stock
        - include_zero_stock=False: Only include products that have existing stock levels
        - product_filter: Filters which products are included
          (All / Specific Categories / Specific Products)
        - count_by_lot/owner/package: Split lines by these dimensions

        Always excludes archived products (active=False).
        """
        env = env_ctx.get()
        StockLevel = get_model("StockLevel")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        InventoryCountLine = get_model("InventoryCountLine")

        # Fetch location and company for filter
        await self.fetch_related("location", "company")
        location = self.location
        if not location:
            location = await self.get_default_location()

        if not location:
            return

        # Build product filter - always exclude archived products and only track_inventory
        # Also filter by company: products with no company (global) or matching company
        company_filter = Q(company__isnull=True)
        if self.company:
            company_filter = company_filter | Q(company=self.company)

        # Kits are excluded on their own merits: a bundle has no physical unit to count —
        # the components on the shelf are what exists, and they are counted in their own
        # right. `is_kit` is a stored column, so this stays a single query.
        product_filter = {"active": True, "track_inventory": True, "is_kit": False}

        if self.product_filter == "Specific Categories":
            await self.fetch_related("categories")
            category_ids = [c.id for c in (self.categories or [])]
            if category_ids:
                product_filter["category__id__in"] = category_ids
            else:
                return
        elif self.product_filter == "Specific Products":
            await self.fetch_related("products")
            specific_ids = [p.id for p in (self.products or [])]
            if specific_ids:
                product_filter["id__in"] = specific_ids
            else:
                return

        # Get filtered products using ORM
        with elevate():
            products = await Product.filter(company_filter, **product_filter).prefetch_related("uom").all()

        product_map = {p.id: p for p in products}

        if not product_map:
            return

        # Get all variants for these products (also exclude archived variants)
        variant_filter = {"product__id__in": list(product_map.keys()), "active": True}
        with elevate():
            variants = await ProductVariant.filter(**variant_filter).prefetch_related("product").all()

        # Build variant_map with product_id for lookup
        variant_map = {}
        variant_product_map = {}  # variant_id -> product_id
        for v in variants:
            variant_map[v.id] = v
            variant_product_map[v.id] = v.product.id if v.product else None

        if not variant_map:
            return

        # Get stock levels at this location for matching variants.
        #
        # Scoped to the count's own company, like the Product read above. StockLevel carries
        # a company, and this read is elevated — which lifts ACLs but not the company filter,
        # and lifts nothing at all when there is no user (a scheduled count). Unscoped, stock
        # belonging to another company could become a line on this company's count sheet and
        # be adjusted by it.
        with elevate():
            stock_levels = (
                await StockLevel.filter(
                    company_filter,
                    location=location,
                    product_variant__id__in=list(variant_map.keys()),
                )
                .prefetch_related("product_variant", "lot", "owner", "package")
                .all()
            )

        # Build line_map from stock levels (products with stock)
        line_map = {}

        for stock_level in stock_levels:
            if not stock_level.product_variant:
                continue

            variant_id = stock_level.product_variant.id
            variant = variant_map.get(variant_id)
            if not variant:
                continue

            product_id = variant_product_map.get(variant_id)
            product = product_map.get(product_id)
            if not product:
                continue

            # Lot/serial-tracked products are always counted per-lot regardless of
            # count_by_lot: a tracked product's stock lives on per-lot levels, and
            # any adjustment it produces must name a lot to be reservable.
            count_by_lot = self.count_by_lot or product.tracking in ["Lot", "Serial"]
            lot = stock_level.lot if count_by_lot else None
            owner = stock_level.owner if self.count_by_owner else None
            package = stock_level.package if self.count_by_package else None

            key = (
                variant_id,
                lot.id if lot else 0,
                owner.id if owner else 0,
                package.id if package else 0,
            )

            entry = line_map.get(key)
            if not entry:
                line_map[key] = {
                    "product_variant": variant,
                    "lot": lot,
                    "owner": owner,
                    "package": package,
                    "expected_qty": stock_level.quantity,
                    "uom": product.uom,
                }
            else:
                entry["expected_qty"] += stock_level.quantity

        # If include_zero_stock, add variants that have no stock levels at this location
        if self.include_zero_stock:
            # Find variants that already have an entry in line_map
            variants_with_stock = {key[0] for key in line_map.keys()}

            for variant_id, variant in variant_map.items():
                if variant_id in variants_with_stock:
                    continue  # Already has a line from stock levels

                product_id = variant_product_map.get(variant_id)
                product = product_map.get(product_id)
                if not product:
                    continue

                # Add entry with 0 expected qty
                key = (variant_id, 0, 0, 0)  # No lot/owner/package for zero-stock
                line_map[key] = {
                    "product_variant": variant,
                    "lot": None,
                    "owner": None,
                    "package": None,
                    "expected_qty": 0,
                    "uom": product.uom,
                }

        # Create lines. When "Default to Current Stock" is on, seed the counted
        # quantity with the expected (current on-hand) quantity so the counter
        # only edits the rows that differ; otherwise start at zero.
        for entry in line_map.values():
            expected = entry["expected_qty"]
            await InventoryCountLine.create(
                inventory_count=self,
                product_variant=entry["product_variant"],
                lot=entry["lot"],
                owner=entry["owner"],
                package=entry["package"],
                uom=entry["uom"],
                expected_qty=expected,
                counted_qty=expected if self.default_current_stock else 0,
            )

    async def action_validate(self):
        """Validate the count and apply adjustments."""
        if self.state != "In Progress":
            raise UserError("Only in-progress counts can be validated.")

        await self.fetch_related("lines", "location")

        if not self.lines:
            raise UserError("No lines to validate.")

        # Create adjustment moves for discrepancies
        await self._create_adjustment_moves()

        self.state = "Done"
        self.end_date = utc_now()
        await self.save()

    async def _create_adjustment_moves(self):
        """Create transfer moves for discrepancies using TransferMove.record().

        TransferMove.record() handles:
        1. Creating an immutable TransferMove record (audit trail)
        2. Creating CostLayer entries (valuation)
        3. Creating StockLedger entry (immutable ledger)
        4. Updating StockLevel with row locking

        Quantities are converted from the line's UoM to the product's base UoM
        before updating stock levels, ensuring consistent stock tracking.

        Inventory adjustments are allowed to create negative stock if the physical
        count shows less than the system expected, as this represents reality.
        """
        env = env_ctx.get()
        TransferMove = get_model("TransferMove")

        for line in self.lines or []:
            # Get difference converted to product's base UoM
            difference = await line.get_difference_in_product_uom()
            if difference == 0:
                continue

            await line.fetch_related("product_variant", "lot", "owner", "package")

            # Adding tracked stock without a lot would strand it (unreservable).
            # Surface it here, per line, rather than letting TransferMove.record
            # raise a move-level error the counter can't map back to a row.
            if difference > 0 and not line.lot:
                await line.product_variant.fetch_related("product")
                if line.product_variant.product.tracking in ["Lot", "Serial"]:
                    raise UserError(
                        t(
                            "'{variant}' is lot/serial tracked — assign a "
                            "lot/serial number to its counted line before validating.",
                            variant=line.product_variant.name,
                        )
                    )

            # Determine source/dest based on adjustment direction
            # Positive difference = increase stock (dest_location set)
            # Negative difference = decrease stock (source_location set)
            if difference > 0:
                source_location = None
                dest_location = self.location
            else:
                source_location = self.location
                dest_location = None

            # Record the adjustment move
            # TransferMove.record() handles creating the move, cost layers,
            # stock ledger, and updating stock levels atomically
            await TransferMove.record(
                product_variant=line.product_variant,
                quantity=abs(difference),
                source_location=source_location,
                dest_location=dest_location,
                move_type="Adjustment",
                lot=line.lot,
                owner=line.owner,
                origin=self.name,
                allow_negative=True,  # Inventory adjustments may correct to lower values
            )

    async def action_cancel(self):
        """Cancel the inventory count."""
        if self.state == "Done":
            raise UserError("Cannot cancel a completed count.")

        self.state = "Cancelled"
        await self.save()

    async def action_draft(self):
        """Reset to draft."""
        if self.state != "Cancelled":
            raise UserError("Only cancelled counts can be reset to draft.")

        # Clear lines using bulk delete for efficiency
        InventoryCountLine = get_model("InventoryCountLine")
        await InventoryCountLine.filter(inventory_count=self).bulk_delete()

        self.state = "Draft"
        self.start_date = None
        self.end_date = None
        await self.save()

    async def action_import_count_lines(self):
        """Open the Import Count Lines wizard."""
        if self.state != "In Progress":
            raise UserError("Can only import count lines for counts that are in progress.")

        return {
            "type": "wizard",
            "model": "ImportCountLinesWizard",
            "title": "Import Count Lines",
            "ctx": {
                "active_id": self.id,
                "default_inventory_count": self.id,
            },
        }


class InventoryCountLine(Model):
    _verbose_name = "Inventory Count Line"
    _name_field = "product_variant"
    _order_by = ["id ASC"]
    _controlled_edits = [{
        "exclusions": ["counted_qty"],
        "condition": "Q(inventory_count__state__in=['In Progress', 'Done', 'Cancelled'])",
    }]

    inventory_count = ManyToOne(
        "InventoryCount",
        related_name="lines",
        required=True,
        description="Inventory Count",
        on_delete="CASCADE",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="inventory_count_lines",
        required=True,
        description="Product",
        on_delete="RESTRICT",
        # Only a stock-tracked product has a counted quantity; a service has nothing on a shelf.
        filter="Q(track_inventory=True)",
    )
    product = ManyToOne(
        "Product",
        related_name="inventory_count_lines",
        description="Product",
        on_delete="RESTRICT",
        related_field="product_variant__product",
        store=False,
    )
    lot = ManyToOne(
        "Lot",
        related_name="inventory_count_lines",
        description="Lot/Serial",
        on_delete="RESTRICT",
    )
    owner = ManyToOne(
        "Contact",
        related_name="inventory_count_lines_owner",
        description="Owner",
        on_delete="SET NULL",
    )
    package = ManyToOne(
        "Package",
        related_name="inventory_count_lines_package",
        description="Package",
        on_delete="SET NULL",
    )
    uom = ManyToOne(
        "UoM",
        related_name="inventory_count_lines",
        description="Unit of Measure",
        on_delete="RESTRICT",
    )
    expected_qty = Float(
        default=0.0,
        precision="uom__rounding",
        description="Expected Qty",
        hint="Quantity according to system (in product's UoM)",
        suffix_field="uom",
    )
    counted_qty = Float(
        default=0.0,
        precision="uom__rounding",
        description="Counted",
        hint="Actually counted quantity",
        suffix_field="uom",
    )
    difference = Float(
        default=0.0,
        precision="uom__rounding",
        description="Difference",
        calculate="compute_difference",
        store=False,
    )
    row_color = Char(
        max_length=20,
        description="Row Color",
        calculate="compute_row_color",
        store=False,
    )

    @Model.calculate("expected_qty", "counted_qty")
    async def compute_difference(self):
        for record in self:
            record.difference = record.counted_qty - record.expected_qty

    @Model.calculate("expected_qty", "counted_qty")
    async def compute_row_color(self):
        """Set row color to red if there's a discrepancy."""
        for record in self:
            diff = record.counted_qty - record.expected_qty
            record.row_color = "red" if abs(diff) > 0.001 else None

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

    async def get_difference_in_product_uom(self) -> float:
        """Get the difference converted to product's base UoM.

        Returns:
            Difference in product's base UoM
        """
        difference = (self.counted_qty) - (self.expected_qty)
        if difference == 0:
            return 0

        await self.fetch_related("uom", "product_variant")
        if not self.uom or not self.product_variant:
            return difference

        await self.product_variant.fetch_related("product")
        product = self.product_variant.product
        if not product:
            return difference

        await product.fetch_related("uom")
        product_uom = product.uom
        if not product_uom:
            return difference

        # Same UoM - no conversion needed
        if self.uom.id == product_uom.id:
            return difference

        # Convert from line UoM to product UoM
        return await self.uom.convert(difference, product_uom)


class FkInventoryCountProduct(Model):
    """Junction table for InventoryCount products."""

    _verbose_name = "Inventory Count Product"

    inventory_count = ManyToOne(
        "InventoryCount",
        related_name="product_links",
        on_delete="CASCADE",
    )
    product = ManyToOne(
        "Product",
        related_name="inventory_count_links",
        on_delete="CASCADE",
    )


class FkInventoryCountCategory(Model):
    """Junction table for InventoryCount categories."""

    _verbose_name = "Inventory Count Category"

    inventory_count = ManyToOne(
        "InventoryCount",
        related_name="category_links",
        on_delete="CASCADE",
    )
    category = ManyToOne(
        "ProductCategory",
        related_name="inventory_count_links",
        on_delete="CASCADE",
    )
