from fullfinity.engine.base import *


async def _resolve_putaway(dest_location, product, product_variant, quantity):
    """Apply putaway rules to dest_location. Returns the storage location to use.

    If no rule matches, returns dest_location unchanged.
    """
    if not dest_location:
        return dest_location
    StorageRule = get_model("StorageRule")
    putaway_dest = await StorageRule.find_storage_location(
        trigger_location=dest_location,
        product=product,
        product_variant=product_variant,
        quantity=quantity,
    )
    return putaway_dest or dest_location


class TransferPlan(Model):
    """
    Transfer plan - demand-level line for transfers.

    TransferPlan represents what needs to be moved (product + quantity), shown
    to users in Draft state. On confirm, plans "explode" into TransferLines
    which are the operation-level records with specific stock levels, lots, and
    reservations.

    This separation provides:
    - Simple user interface in Draft (just product + qty)
    - Detailed operation records on confirm (lots, stock levels, reservations)
    - Clean architecture for backorders and partial fulfillment
    - Easy integration with SO/PO (they create plans, not lines)

    Lifecycle:
    1. Created in Draft (by user or from SO/PO)
    2. On confirm: explodes into TransferLine(s) with reservations
    3. Plans persist for reference and potential re-explosion on edit
    """

    _verbose_name = "Transfer Plan"
    _name_field = "product_variant"
    _order_by = ["sequence ASC", "id ASC"]

    transfer = ManyToOne(
        "Transfer",
        related_name="plans",
        required=True,
        description="Transfer",
        on_delete="CASCADE",
    )

    # Related field for view conditions
    transfer_state = Char(
        max_length=20,
        description="Transfer State",
        related_field="transfer__state",
        store=False,
    )

    sequence = Integer(default=10, description="Sequence")

    # Core demand: what product and how much
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="transfer_plans",
        required=True,
        description="Product",
        on_delete="RESTRICT",
        hint="The product variant to transfer.",
    )

    # Related field to product template
    product = ManyToOne(
        "Product",
        related_name="transfer_plans",
        description="Product Template",
        on_delete="RESTRICT",
        related_field="product_variant__product",
        store=False,
    )

    product_description = Char(
        max_length=500,
        description="Description",
        calculate="compute_product_description",
        store=False,
    )

    quantity = Float(
        default=0.0,
        precision="uom__rounding",
        description="Quantity",
        hint="Planned quantity to move",
    )

    uom = ManyToOne(
        "UoM",
        related_name="transfer_plans",
        description="Unit of Measure",
        on_delete="RESTRICT",
    )

    # Optional per-line route override. When set, this route wins over
    # product/warehouse routes during chain resolution. Used by SO/MO lines
    # to force a specific flow (e.g. drop-ship one line on an otherwise
    # standard order).
    route = ManyToOne(
        "Route",
        related_name="transfer_plans",
        description="Route Override",
        on_delete="SET NULL",
        hint="Optional route to use for this line. Overrides product/warehouse routes.",
    )

    # Optional lot hint (for receipts where user knows the lot upfront)
    lot = ManyToOne(
        "Lot",
        related_name="transfer_plans",
        description="Lot/Serial",
        on_delete="RESTRICT",
        hint="Optional: specific lot to use. For outbound, auto-selected by FIFO/FEFO.",
    )

    # Optional location overrides (typically inherited from Transfer header)
    source_location = ManyToOne(
        "Location",
        related_name="transfer_plans_source",
        description="Source Location",
        on_delete="SET NULL",
        hint="Optional source location override for this line",
    )
    dest_location = ManyToOne(
        "Location",
        related_name="transfer_plans_dest",
        description="Destination Location",
        on_delete="SET NULL",
        hint="Optional destination location override for this line",
    )

    # Owner tracking (consignment)
    owner = ManyToOne(
        "Contact",
        related_name="transfer_plans_owner",
        description="Owner",
        on_delete="SET NULL",
        hint="Owner of the stock for consignment flows",
    )

    # Product packaging support
    packaging = ManyToOne(
        "ProductPackaging",
        related_name="transfer_plans",
        description="Packaging",
        on_delete="SET NULL",
        hint="Product packaging unit (e.g., Box of 12)",
    )
    packaging_qty = Float(
        default=0.0,
        precision=3,
        description="# Packages",
        hint="Number of packages (multiplied by packaging quantity to get total)",
    )

    # Origin document reference (e.g., from SaleOrderLine)
    origin_model = Char(
        max_length=100,
        description="Origin Model",
        hint="Model name of the source document (e.g., SaleOrderLine)",
    )
    origin_id = Integer(
        description="Origin ID",
        hint="Record ID of the source document",
    )

    # Computed fields
    exploded_quantity = Float(
        default=0.0,
        precision="uom__rounding",
        description="Exploded Qty",
        calculate="compute_exploded_quantity",
        store=False,
        hint="Quantity that has been exploded into TransferLines",
    )
    shortfall = Float(
        default=0.0,
        precision="uom__rounding",
        description="Shortfall",
        calculate="compute_shortfall",
        store=False,
        hint="Quantity that could not be reserved (demand > available)",
    )
    done_qty = Float(
        default=0.0,
        precision="uom__rounding",
        description="Done",
        calculate="compute_done_qty",
        store=False,
    )

    @Model.calculate("product_variant", "product_variant__name")
    async def compute_product_description(self):
        for record in self:
            if record.product_variant:
                await record.fetch_related("product_variant")
                record.product_description = record.product_variant.name

    @Model.calculate()
    async def compute_exploded_quantity(self):
        """Sum of planned_qty from related TransferLines."""
        TransferLine = get_model("TransferLine")
        for record in self:
            total = (
                await TransferLine.filter(
                    transfer_plan=record,
                ).sum("planned_qty")
                or 0
            )
            record.exploded_quantity = total

    @Model.calculate()
    async def compute_shortfall(self):
        """Quantity that could not be reserved."""
        for record in self:
            await record.compute_exploded_quantity()
            record.shortfall = max(0, (record.quantity or 0) - (record.exploded_quantity or 0))

    @Model.calculate()
    async def compute_done_qty(self):
        """Sum of done_qty from related TransferLines."""
        TransferLine = get_model("TransferLine")
        for record in self:
            record.done_qty = (
                await TransferLine.filter(
                    transfer_plan=record,
                ).sum("done_qty")
                or 0
            )

    @Model.ui_effect("product_variant")
    async def on_product_variant_change(self):
        """Set default UoM from product when variant changes."""
        if self.product_variant:
            await self.fetch_related("product_variant")
            await self.product_variant.fetch_related("product")
            product = self.product_variant.product
            if product:
                await product.fetch_related("uom")
                if product.uom:
                    self.uom = product.uom
        # Clear packaging when product changes
        self.packaging = None
        self.packaging_qty = 0

    @Model.ui_effect("packaging", "packaging_qty")
    async def on_packaging_change(self):
        """Calculate quantity from packaging."""
        if self.packaging and self.packaging_qty:
            await self.fetch_related("packaging")
            self.quantity = (self.packaging.qty or 1) * self.packaging_qty

    @Model.validate("quantity")
    async def validate_quantity(self):
        if self.quantity < 0:
            raise UserError("Quantity cannot be negative.")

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
        """Ensure UoM is compatible with product's UoM."""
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

        if not await self.uom.is_compatible(product_uom):
            await self.uom.fetch_related("category")
            await product_uom.fetch_related("category")
            uom_cat = self.uom.category.name if self.uom.category else "No Category"
            product_cat = product_uom.category.name if product_uom.category else "No Category"
            raise UserError(
                f"UoM '{self.uom.name}' ({uom_cat}) is not compatible with "
                f"product UoM '{product_uom.name}' ({product_cat})."
            )

    async def explode(self, allow_partial=False):
        """
        Explode this plan into TransferLine(s) with reservations.

        Called during Transfer.action_confirm() for outbound transfers.
        Creates TransferLine records linked to specific stock levels via reservations.

        Args:
            allow_partial: If True, create lines for available stock even if
                          less than requested. If False, raise on insufficient stock.

        Returns:
            List of created TransferLine records

        Raises:
            UserError: If insufficient stock and allow_partial=False
        """
        await self.fetch_related(
            "transfer", "product_variant", "uom", "lot", "owner", "source_location", "dest_location"
        )
        await self.transfer.fetch_related("transfer_type", "source_location", "dest_location")

        TransferLine = get_model("TransferLine")
        StockReservation = get_model("StockReservation")

        # Determine source location
        source_location = self.source_location or self.transfer.source_location

        # For receipts, no reservation needed - just create the line(s)
        if self.transfer.transfer_type.move_type == "Receipt":
            await self.product_variant.fetch_related("product")
            product = self.product_variant.product

            # Apply putaway rules: route to the correct storage bin if a rule matches
            raw_dest = self.dest_location or self.transfer.dest_location
            dest = await _resolve_putaway(raw_dest, product, self.product_variant, self.quantity)

            # Serial-tracked: one line per unit (each serial = qty 1)
            if product and product.tracking == "Serial":
                lines = []
                qty = int(self.quantity)
                for _ in range(qty):
                    # Propagate lot only when qty=1 (single known serial pre-assigned)
                    line_lot = self.lot if qty == 1 else None
                    lines.append(
                        await TransferLine.create(
                            transfer=self.transfer,
                            transfer_plan=self,
                            product_variant=self.product_variant,
                            planned_qty=1,
                            uom=self.uom,
                            lot=line_lot,
                            owner=self.owner,
                            source_location=self.source_location,
                            dest_location=dest,
                        )
                    )
                return lines

            line = await TransferLine.create(
                transfer=self.transfer,
                transfer_plan=self,
                product_variant=self.product_variant,
                planned_qty=self.quantity,
                uom=self.uom,
                lot=self.lot,
                owner=self.owner,
                source_location=self.source_location,
                dest_location=dest,
            )
            return [line]

        # For outbound/internal, reserve stock and create lines per reservation
        if not source_location:
            raise UserError(
                "Source location is required for outbound transfers. Set it on the transfer or on this line."
            )

        # Reserve stock - this finds stock levels and creates StockReservation records
        reservations = await StockReservation.reserve_stock(
            product_variant=self.product_variant,
            location=source_location,
            quantity=self.quantity,
            lot=self.lot,
            owner=self.owner,
            origin_model="Transfer",
            origin_id=self.transfer.id,
            origin_line_model="TransferPlan",
            origin_line_id=self.id,
            origin_reference=self.transfer.name,
            allow_partial=allow_partial,
            priority=self.transfer.priority,
        )

        if not reservations:
            if not allow_partial:
                raise UserError(
                    f"No stock available for {self.product_variant.name} "
                    f"at {source_location.complete_name or source_location.name}."
                )
            # Create unreserved line so the demand is still visible
            # planned_qty=0 because nothing is actually reserved
            line = await TransferLine.create(
                transfer=self.transfer,
                transfer_plan=self,
                product_variant=self.product_variant,
                planned_qty=0,
                uom=self.uom,
                lot=self.lot,
                owner=self.owner,
                source_location=source_location,
                dest_location=self.dest_location or self.transfer.dest_location,
            )
            return [line]

        # Create one TransferLine per reservation (1:1 mapping)
        # Each line uses the reservation's actual location since stock may come
        # from different warehouse locations than originally requested
        lines = []
        for reservation in reservations:
            await reservation.fetch_related("stock_level", "lot", "location")

            # Get lot from reservation (may differ from plan if FIFO/FEFO selected different)
            line_lot = reservation.lot or self.lot

            # Use the reservation's location - stock might be in WH/StockA, WH/StockB, etc.
            line_source_location = reservation.location or source_location

            line = await TransferLine.create(
                transfer=self.transfer,
                transfer_plan=self,
                product_variant=self.product_variant,
                planned_qty=reservation.quantity,
                uom=self.uom,
                lot=line_lot,
                owner=self.owner,
                source_location=line_source_location,
                dest_location=self.dest_location or self.transfer.dest_location,
                reservation=reservation,
            )
            lines.append(line)

        return lines

    async def release_and_re_explode(self):
        """
        Release existing reservations and re-explode this plan.

        Called when a plan is edited after confirmation. This allows
        surgical updates without affecting other plans on the transfer.

        Returns:
            List of newly created TransferLine records
        """
        TransferLine = get_model("TransferLine")
        StockReservation = get_model("StockReservation")

        # Find existing lines for this plan
        existing_lines = await TransferLine.filter(transfer_plan=self).all()

        # Release reservations for existing lines
        for line in existing_lines:
            await line.fetch_related("reservation")
            if line.reservation and line.reservation.state in ["Reserved", "Partially Consumed"]:
                await line.reservation.release()

        # Delete existing lines
        if existing_lines:
            await TransferLine.delete(existing_lines)

        # Re-explode with current quantity
        await self.fetch_related("transfer")
        reservation_policy = self.transfer.transfer_type.reservation_policy or "Strict"
        allow_partial = reservation_policy == "Partial"

        return await self.explode(allow_partial=allow_partial)
