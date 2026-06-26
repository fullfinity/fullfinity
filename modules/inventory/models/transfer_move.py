from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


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
    )
    location_to = ManyToOne(
        "Location",
        related_name="moves_to",
        description="Destination Location",
        on_delete="CASCADE",
        hint="NULL for deliveries (goods going outside)",
    )
    quantity = Float(default=0.0, precision="uom__rounding", description="Quantity")
    move_date = Datetime(description="Date of Movement", required=True)

    move_type = Selection(
        choices=["Receipt", "Delivery", "Internal", "Adjustment", "Scrap"],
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
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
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
    origin = Char(max_length=255, description="Source Document")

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
            record.total_cost = (record.quantity or 0) * (record.unit_cost or 0)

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

    async def update(cls, records, **vals):
        """Prevent modifications after creation.

        Transfer moves are immutable audit records. Once created, they
        cannot be modified. Create a new adjustment move to correct errors.
        """
        raise UserError("Transfer moves cannot be modified. Create a new adjustment move to correct errors.")

    async def delete(cls, records):
        """Prevent deletion.

        Transfer moves form an immutable audit trail and cannot be deleted.
        """
        raise UserError("Transfer moves cannot be deleted. They form an immutable audit trail.")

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
        uom=None,
        source_package=None,
        result_package=None,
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

        # Validate lot requirements for tracked products
        if product.tracking in ["Lot", "Serial"]:
            if move_type not in ["Adjustment"] and not lot:
                raise UserError(
                    f"Product '{product.name}' requires lot/serial tracking. A lot must be specified for this move."
                )

        # Validate serial quantity
        if product.tracking == "Serial" and lot and quantity != 1:
            raise UserError(f"Serial-tracked product '{product.name}' must have quantity 1. Got quantity {quantity}.")

        # Determine allow_negative from product if not specified
        if allow_negative is None:
            allow_negative = product.allow_negative_stock

        # Build move values — UOM from caller (transaction), fallback to product
        move_vals = {
            "product_variant": product_variant,
            "uom": uom or product.uom,
            "location_from": source_location,
            "location_to": dest_location,
            "quantity": quantity,
            "move_type": move_type,
            "move_date": datetime.now(),
            "origin": origin,
        }

        if transfer:
            move_vals["transfer"] = transfer
        if lot:
            move_vals["lot"] = lot
        if owner:
            move_vals["owner"] = owner
        if unit_cost is not None:
            move_vals["unit_cost"] = unit_cost
        elif product:
            move_vals["unit_cost"] = await product.get_cost()

        # Create the move record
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

        # Update stock levels if not skipped
        if not skip_stock_level_update and product.track_inventory:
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
                        allow_negative=allow_negative,
                    )
                elif dest_location:
                    await StockLevel.update_quantity(
                        product_variant=product_variant,
                        location=dest_location,
                        quantity_change=quantity,
                        lot=lot,
                        allow_negative=allow_negative,
                    )
            else:
                # Standard moves: decrease source, increase destination
                # Decrease source location (not for Receipt) — drawn from the
                # source package when the line specifies one.
                if source_location and move_type != "Receipt":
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
                if dest_location and move_type not in ["Delivery", "Scrap"]:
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

        return move
