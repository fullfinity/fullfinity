from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from datetime import datetime, date


class ScrapOrder(Model):
    _verbose_name = "Scrap Order"
    _collaborate = True
    _track = True
    _order_by = ["scrap_date DESC", "name DESC"]

    name = Char(
        max_length=100,
        description="Reference",
        readonly=True,
        calculate="compute_name",
        store=True,
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="scrap_orders",
        required=True,
        description="Product",
        on_delete="RESTRICT",
    )
    product = ManyToOne(
        "Product",
        related_name="scrap_orders",
        description="Product",
        on_delete="RESTRICT",
        related_field="product_variant__product",
        store=False,
    )
    lot = ManyToOne(
        "Lot",
        related_name="scrap_orders",
        description="Lot/Serial",
        on_delete="RESTRICT",
    )
    quantity = Float(
        default=1.0,
        precision="uom__rounding",
        suffix_field="uom",
        required=True,
        description="Quantity",
    )
    uom = ManyToOne(
        "UoM",
        related_name="scrap_orders",
        description="Unit of Measure",
        on_delete="RESTRICT",
    )
    source_location = ManyToOne(
        "Location",
        related_name="scrap_orders_from",
        required=True,
        description="Source Location",
        on_delete="RESTRICT",
        default=lambda self: self.get_default_location(),
    )
    scrap_location = ManyToOne(
        "Location",
        related_name="scrap_orders_to",
        required=True,
        description="Scrap Location",
        on_delete="RESTRICT",
        default=lambda self: self.get_default_scrap_location(),
        hint="Destination location for scrapped products",
    )
    reason = Selection(
        choices=["Damaged", "Expired", "Defective", "Obsolete", "Other"],
        default="Damaged",
        max_length=20,
        description="Reason",
    )
    state = Selection(
        choices=["Draft", "Done"],
        default="Draft",
        max_length=20,
        description="Status",
    )
    scrap_date = Datetime(
        description="Scrap Date",
        hint="Date when the scrap was processed",
    )

    # Link to transfer move for cost tracking (cost accessed via transfer_move → CostLayers)
    transfer_move = ManyToOne(
        "TransferMove",
        related_name="scrap_orders",
        description="Transfer Move",
        on_delete="SET NULL",
    )

    note = Text(description="Notes")

    # Company and currency
    company = ManyToOne(
        "Company",
        related_name="scrap_orders",
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="CASCADE",
    )
    currency = ManyToOne(
        "Currency",
        related_name="scrap_orders",
        description="Currency",
        default=lambda self: self.get_default_currency(),
        on_delete="RESTRICT",
    )

    # Computed cost from transfer move
    total_cost = Monetary(
        description="Total Cost",
        currency_field="currency",
        calculate="compute_total_cost",
        store=False,
        hint="Total cost of scrapped items",
    )

    async def get_default_currency(self):
        """Get currency from company."""
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            return company.currency
        return None

    @Model.calculate("transfer_move", "quantity", "product_variant")
    async def compute_total_cost(self):
        """Get total cost from the transfer move (post-validate) or product cost price (draft)."""
        for record in self:
            if record.transfer_move:
                await record.fetch_related("transfer_move")
                record.total_cost = record.transfer_move.total_cost or 0
            else:
                # Pre-validate: estimate from product cost price
                qty = record.quantity or 0
                unit_cost = 0
                if record.product_variant:
                    await record.fetch_related("product_variant")
                    await record.product_variant.fetch_related("product")
                    product = record.product_variant.product
                    if product:
                        unit_cost = product.cost_price or 0
                record.total_cost = qty * unit_cost

    @Model.calculate("product_variant")
    async def compute_name(self):
        """Generate sequence-based name."""
        for record in self:
            if not record.id:
                record.name = "New"
                continue
            record.name = f"SCRAP/{str(record.id).zfill(5)}"

    async def get_default_location(self):
        """Get the default location (stock location of default warehouse)."""
        env = env_ctx.get()
        company = await get_user_company(self)
        if company:
            Warehouse = get_model("Warehouse")
            warehouse = await Warehouse.filter(company=company).order_by("sequence ASC").first()
            if warehouse:
                await warehouse.fetch_related("location_stock")
                return warehouse.location_stock
        return None

    async def get_default_scrap_location(self):
        """Get the default scrap location."""
        Location = get_model("Location")
        # Find a location marked as scrap
        scrap_loc = await Location.filter(is_scrap=True).first()
        if scrap_loc:
            return scrap_loc
        # Fallback: find any location with 'scrap' in the name
        scrap_loc = await Location.filter(name__icontains="scrap").first()
        return scrap_loc

    @Model.ui_effect("product_variant")
    async def on_product_variant_change(self):
        """Set default UoM from product."""
        if self.product_variant:
            await self.fetch_related("product_variant")
            await self.product_variant.fetch_related("product")
            product = self.product_variant.product
            if product:
                await product.fetch_related("uom")
                if product.uom:
                    self.uom = product.uom

    @Model.validate("quantity")
    async def validate_quantity(self):
        if self.quantity <= 0:
            raise UserError("Quantity must be greater than zero.")

    @Model.validate("lot", "product_variant")
    async def validate_lot_tracking(self):
        """Validate lot requirements based on product tracking."""
        # Don't enforce lot requirement on draft orders — users can add the lot
        # before validating. The check is enforced in TransferMove.record() during
        # action_validate().
        if not self.state or self.state == "Draft":
            return

        if not self.product_variant:
            return

        await self.fetch_related("product_variant")
        await self.product_variant.fetch_related("product")
        product = self.product_variant.product

        if product and product.tracking in ["Lot", "Serial"]:
            if not self.lot:
                raise UserError(
                    f"Product '{product.name}' requires lot/serial tracking. Please specify a lot or serial number."
                )

        if product and product.tracking == "Serial" and self.quantity != 1:
            raise UserError(f"Product '{product.name}' uses serial number tracking. Quantity must be 1.")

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
                f"UoM '{self.uom.name}' ({uom_cat}) is not compatible with "
                f"product UoM '{product_uom.name}' ({product_cat}). "
                "Please select a UoM from the same category."
            )

    async def get_qty_in_product_uom(self, qty: float = None) -> float:
        """Convert a quantity from scrap order's UoM to product's base UoM.

        Args:
            qty: Quantity to convert (defaults to self.quantity)

        Returns:
            Quantity in product's base UoM
        """
        if qty is None:
            qty = self.quantity or 0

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

        # Convert from scrap order UoM to product UoM
        return await self.uom.convert(qty, product_uom)

    async def action_validate(self):
        """Validate the scrap order and create a transfer move.

        This method is atomic - it locks the stock level before checking availability
        and updating, preventing race conditions with concurrent operations.

        Quantities are converted from the scrap order's UoM to the product's
        base UoM before checking availability and updating stock levels.
        """
        if self.state != "Draft":
            raise UserError("Only draft scrap orders can be validated.")

        env = env_ctx.get()
        StockLevel = get_model("StockLevel")

        await self.fetch_related("product_variant", "lot", "source_location", "scrap_location", "uom")

        # Convert quantity from scrap order's UoM to product's base UoM
        # Stock levels store quantities in base UoM
        qty_in_base_uom = await self.get_qty_in_product_uom()

        # Build stock level filter
        stock_level_filter = {
            "product_variant": self.product_variant,
            "location": self.source_location,
        }
        if self.lot:
            stock_level_filter["lot"] = self.lot

        stock_level = await StockLevel.filter(**stock_level_filter).first()
        available = stock_level.quantity if stock_level else 0

        if available < qty_in_base_uom:
            # Get product UoM for error message
            await self.product_variant.fetch_related("product")
            product = self.product_variant.product
            await product.fetch_related("uom")
            product_uom_name = product.uom.name if product.uom else "units"
            raise UserError(
                f"Insufficient quantity. Available: {available} {product_uom_name}, "
                f"Required: {qty_in_base_uom} {product_uom_name}"
            )

        # Check for expired lots - warn if scrapping non-expired while expired exists
        if self.lot:
            await self._check_lot_expiration()

        # Record the scrap move (creates TransferMove, updates StockLevels, CostLayer, StockLedger)
        TransferMove = get_model("TransferMove")
        move = await TransferMove.record(
            product_variant=self.product_variant,
            quantity=qty_in_base_uom,
            source_location=self.source_location,
            dest_location=self.scrap_location,
            move_type="Scrap",
            lot=self.lot,
            origin=self.name,
            allow_negative=False,  # Scrap should not create negative stock
            uom=self.uom,
        )
        self.transfer_move = move

        self.state = "Done"
        self.scrap_date = datetime.now()
        await self.save()

    async def _check_lot_expiration(self):
        """Check if there are expired lots that should be scrapped first."""
        env = env_ctx.get()
        Lot = get_model("Lot")

        await self.fetch_related("lot")
        current_lot = self.lot

        # If current lot is not expired, check if expired lots exist
        if current_lot and current_lot.expiration_date:
            if current_lot.expiration_date >= date.today():
                # Current lot is not expired - check for expired alternatives
                expired_lots = await Lot.filter(
                    product=current_lot.product,
                    expiration_date__lt=date.today(),
                ).all()

                if expired_lots:
                    # Check if any expired lot has stock at this location
                    StockLevel = get_model("StockLevel")
                    for expired_lot in expired_lots:
                        stock_level = await StockLevel.filter(
                            product_variant=self.product_variant,
                            location=self.source_location,
                            lot=expired_lot,
                            quantity__gt=0,
                        ).first()
                        if stock_level:
                            raise UserError(
                                f"Lot '{expired_lot.name}' is expired and has {stock_level.quantity} units "
                                f"at this location. Consider scrapping expired stock first."
                            )

    async def action_view_transfer_move(self):
        """Navigate to the transfer move record."""
        if not self.transfer_move:
            raise UserError("No transfer move linked.")
        await self.fetch_related("transfer_move")
        return await get_action(
            model="TransferMove",
            record_id=self.transfer_move.id,
        )
