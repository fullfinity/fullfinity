from fullfinity.engine.base import *


class TransferLine(Model):
    """
    Transfer line - a single product/variant being transferred.

    Like StockLevel, TransferLine is variant-centric: product_variant is the primary reference.
    The product field is a computed related field from the variant for convenience.
    """

    _verbose_name = "Transfer Line"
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

    product_description = Char(
        max_length=500,
        description="Description",
        calculate="compute_product_description",
        store=False,
    )
    planned_qty = Float(
        default=0.0,
        precision="uom__rounding",
        description="Qty Reserved",
        hint="Reserved quantity from this location",
        suffix_field="uom",
    )
    done_qty = Float(
        default=0.0,
        precision="uom__rounding",
        description="Qty Done",
        suffix_field="uom",
        hint="Actually processed quantity",
    )
    uom = ManyToOne(
        "UoM",
        related_name="transfer_lines",
        description="Unit of Measure",
        on_delete="RESTRICT",
    )

    # Lot tracking
    lot = ManyToOne(
        "Lot",
        related_name="transfer_lines",
        description="Lot/Serial",
        on_delete="RESTRICT",
        hint="Required for products with lot or serial tracking",
    )
    lot_name = Char(
        max_length=100,
        description="Lot/Serial Name",
        hint="Enter or generate a lot/serial number name. Resolved to a Lot record on validation.",
    )

    # Optional per-line location overrides
    source_location = ManyToOne(
        "Location",
        related_name="transfer_lines_source",
        description="Source Location",
        on_delete="SET NULL",
        hint="Optional source location override for this line",
    )
    dest_location = ManyToOne(
        "Location",
        related_name="transfer_lines_dest",
        description="Destination Location",
        on_delete="SET NULL",
        hint="Optional destination location override for this line",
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
        description="# Packages",
        hint="Number of packages (multiplied by packaging quantity to get total)",
    )

    # Computed
    remaining_qty = Float(
        default=0.0,
        precision="uom__rounding",
        description="Remaining",
        calculate="compute_remaining_qty",
        store=False,
    )
    reservation_status = Char(
        max_length=50,
        description="Reserved",
        calculate="compute_reservation_status",
        store=False,
    )

    @Model.calculate("product_variant", "product_variant__name")
    async def compute_product_description(self):
        for record in self:
            if record.product_variant:
                await record.fetch_related("product_variant")
                record.product_description = record.product_variant.name

    @Model.calculate("planned_qty", "done_qty")
    async def compute_remaining_qty(self):
        for record in self:
            record.remaining_qty = max(0, (record.planned_qty or 0) - (record.done_qty or 0))

    @Model.calculate("planned_qty", "transfer_plan", "uom")
    async def compute_reservation_status(self):
        """Compute reservation display: 'Available', 'Waiting', or '3 of 10 Units'."""
        for record in self:
            demand = 0
            if record.transfer_plan:
                await record.fetch_related("transfer_plan")
                demand = record.transfer_plan.quantity or 0
            else:
                demand = record.planned_qty or 0

            reserved = record.planned_qty or 0

            if demand <= 0 or reserved >= demand:
                record.reservation_status = "Available"
            elif reserved > 0:
                await record.fetch_related("uom")
                uom_name = record.uom.name if record.uom else ""
                rounding = record.uom.rounding if record.uom else 0.01
                precision = max(0, len(str(rounding).rstrip("0").split(".")[-1])) if rounding else 0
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
        """Set default UoM and clear lot when variant changes."""
        self.lot = None
        self.lot_name = None
        if self.product_variant:
            await self.fetch_related("product_variant")
            await self.product_variant.fetch_related("product")
            product = self.product_variant.product
            if product:
                await product.fetch_related("uom")
                if product.uom:
                    self.uom = product.uom
        # Clear packaging when product changes (it may not be valid for new product)
        self.packaging = None
        self.packaging_qty = 0

    @Model.ui_effect("packaging", "packaging_qty")
    async def on_packaging_change(self):
        """Calculate planned_qty from packaging quantity."""
        if self.packaging and self.packaging_qty:
            await self.fetch_related("packaging")
            self.planned_qty = (self.packaging.qty or 1) * self.packaging_qty

    @Model.validate("planned_qty", "done_qty")
    async def validate_quantities(self):
        if self.planned_qty < 0:
            raise UserError("Planned quantity cannot be negative.")
        if self.done_qty < 0:
            raise UserError("Done quantity cannot be negative.")
        if (self.done_qty or 0) > (self.planned_qty or 0):
            raise UserError(f"Done quantity ({self.done_qty}) cannot exceed planned quantity ({self.planned_qty}).")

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

        # Only validate lot requirements when done_qty > 0 (actual processing)
        if self.done_qty and self.done_qty > 0:
            has_lot = bool(self.lot) or bool(self.lot_name)

            if product.tracking == "Lot":
                if not has_lot:
                    raise UserError(
                        f"Product '{self.product_variant.name}' requires lot tracking. Please specify a lot number."
                    )
            elif product.tracking == "Serial":
                if not has_lot:
                    raise UserError(
                        f"Product '{self.product_variant.name}' requires serial number tracking. "
                        "Please specify a serial number."
                    )
                if self.done_qty != 1:
                    raise UserError(
                        f"Product '{self.product_variant.name}' uses serial number tracking. "
                        "Each line must have a quantity of 1."
                    )

    @Model.validate("lot", "product_variant")
    async def validate_lot_product_match(self):
        """Ensure lot belongs to the same product."""
        if self.lot and self.product_variant:
            await self.fetch_related("lot", "product_variant")
            await self.product_variant.fetch_related("product")
            await self.lot.fetch_related("product")

            if self.lot.product.id != self.product_variant.product.id:
                raise UserError(f"Lot '{self.lot.name}' belongs to a different product.")

    @Model.validate("packaging", "product_variant")
    async def validate_packaging_product_match(self):
        """Ensure packaging belongs to the same product."""
        if self.packaging and self.product_variant:
            await self.fetch_related("packaging", "product_variant")
            await self.product_variant.fetch_related("product")
            await self.packaging.fetch_related("product")

            if self.packaging.product.id != self.product_variant.product.id:
                raise UserError(f"Packaging '{self.packaging.name}' belongs to a different product.")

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
        """Convert a quantity from line's UoM to product's base UoM.

        Args:
            qty: Quantity to convert (defaults to done_qty)

        Returns:
            Quantity in product's base UoM
        """
        if qty is None:
            qty = self.done_qty or 0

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
        return await self.uom.convert(qty, product_uom)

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
                    source_location=self.source_location,
                    dest_location=self.dest_location,
                )
            )

        await self.delete()
        return created
