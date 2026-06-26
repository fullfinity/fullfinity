from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class ReplenishmentRule(Model):
    _verbose_name = "Replenishment Rule"
    _track = True
    _order_by = ["product_variant ASC", "location ASC"]

    active = Boolean(default=True, description="Active")
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="replenishment_rules",
        required=True,
        description="Product",
        on_delete="CASCADE",
    )
    product = ManyToOne(
        "Product",
        related_name="replenishment_rules",
        description="Product",
        on_delete="CASCADE",
        related_field="product_variant__product",
        store=False,
    )
    uom = ManyToOne(
        "UoM",
        related_name="replenishment_rules",
        description="Unit of Measure",
        on_delete="RESTRICT",
        related_field="product_variant__product__uom",
        store=False,
    )
    location = ManyToOne(
        "Location",
        related_name="replenishment_rules",
        required=True,
        description="Location",
        on_delete="CASCADE",
        default=lambda self: self.get_default_location(),
        hint="Location to monitor and replenish",
    )
    warehouse = ManyToOne(
        "Warehouse",
        related_name="replenishment_rules",
        description="Warehouse",
        on_delete="CASCADE",
        default=lambda self: self.get_default_warehouse(),
    )

    # Thresholds
    minimum_qty = Float(
        default=0.0,
        precision="uom__rounding",
        suffix_field="uom",
        description="Minimum Quantity",
        hint="Reorder point - trigger replenishment when stock falls below this",
    )
    maximum_qty = Float(
        default=0.0,
        precision="uom__rounding",
        suffix_field="uom",
        description="Maximum Quantity",
        hint="Order up to this quantity",
    )
    quantity_multiple = Float(
        default=1.0,
        precision="uom__rounding",
        suffix_field="uom",
        description="Quantity Multiple",
        hint="Order in multiples of this quantity",
    )

    # Replenishment method - only Transfer is implemented currently
    # Buy requires Purchase module, Manufacture requires Manufacturing module
    replenish_method = Selection(
        choices=["Transfer", "Buy", "Manufacture"],
        default="Transfer",
        max_length=20,
        description="Replenishment Method",
    )
    source_location = ManyToOne(
        "Location",
        related_name="replenishment_rules_source",
        description="Source Location",
        on_delete="SET NULL",
        hint="Location to transfer stock from",
    )

    # UI visibility field
    show_replenishment_method = Boolean(
        default=False,
        description="Show Replenishment Method",
        calculate="compute_show_replenishment_method",
        store=False,
    )

    # Timing
    lead_days = Integer(
        default=0,
        description="Lead Time (days)",
        hint="Expected lead time for replenishment",
    )

    # Computed fields
    current_qty = Float(
        default=0.0,
        precision="uom__rounding",
        suffix_field="uom",
        description="Current Quantity",
        calculate="compute_current_qty",
        store=False,
    )
    forecasted_qty = Float(
        default=0.0,
        precision="uom__rounding",
        suffix_field="uom",
        description="Forecasted Quantity",
        calculate="compute_forecasted_qty",
        store=False,
    )
    needs_replenishment = Boolean(
        default=False,
        description="Needs Replenishment",
        calculate="compute_current_qty",
        store=True,
    )
    suggested_qty = Float(
        default=0.0,
        precision="uom__rounding",
        suffix_field="uom",
        description="Suggested Quantity",
        calculate="compute_suggested_qty",
        store=False,
    )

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

    async def get_default_warehouse(self):
        """Get the default warehouse."""
        env = env_ctx.get()
        company = await get_user_company(self)
        if company:
            Warehouse = get_model("Warehouse")
            warehouse = await Warehouse.filter(company=company).order_by("sequence ASC").first()
            return warehouse
        return None

    @Model.calculate("product_variant", "location", "minimum_qty")
    async def compute_current_qty(self):
        """Get current quantity at the location and check if replenishment needed."""
        env = env_ctx.get()
        StockLevel = get_model("StockLevel")
        for record in self:
            await record.fetch_related("product_variant", "location")
            if not record.product_variant or not record.location:
                record.current_qty = 0
                record.needs_replenishment = False
                continue
            record.current_qty = await StockLevel.get_quantity(
                product_variant=record.product_variant,
                location=record.location,
            )
            record.needs_replenishment = record.current_qty < record.minimum_qty
            if record.id and not record._ctx.get("skip_needs_replenishment_update"):
                await record.with_ctx(skip_needs_replenishment_update=True).update(
                    needs_replenishment=record.needs_replenishment
                )

    @Model.calculate("product_variant", "location")
    async def compute_forecasted_qty(self):
        """Compute forecasted quantity after pending operations.

        This efficiently queries incoming and outgoing transfer lines
        at the database level rather than loading all lines into memory.
        """
        env = env_ctx.get()
        TransferLine = get_model("TransferLine")

        for record in self:
            # Start with current quantity
            await record.compute_current_qty()
            await record.fetch_related("product_variant", "location")

            if not record.product_variant or not record.location:
                record.forecasted_qty = record.current_qty
                continue

            # Pending states for transfers that will affect stock
            pending_states = ["Draft", "Waiting", "Ready", "In Progress"]

            # Calculate incoming quantity (transfers TO this location)
            # Filter at DB level for performance
            incoming_sum = (
                await TransferLine.filter(
                    product_variant=record.product_variant,
                    dest_location=record.location,
                    transfer__state__in=pending_states,
                ).sum("planned_qty")
                or 0
            )

            incoming_done = (
                await TransferLine.filter(
                    product_variant=record.product_variant,
                    dest_location=record.location,
                    transfer__state__in=pending_states,
                ).sum("done_qty")
                or 0
            )

            incoming_pending = incoming_sum - incoming_done

            # Calculate outgoing quantity (transfers FROM this location)
            outgoing_sum = (
                await TransferLine.filter(
                    product_variant=record.product_variant,
                    source_location=record.location,
                    transfer__state__in=pending_states,
                ).sum("planned_qty")
                or 0
            )

            outgoing_done = (
                await TransferLine.filter(
                    product_variant=record.product_variant,
                    source_location=record.location,
                    transfer__state__in=pending_states,
                ).sum("done_qty")
                or 0
            )

            outgoing_pending = outgoing_sum - outgoing_done

            # Forecasted = current + incoming - outgoing
            record.forecasted_qty = record.current_qty + incoming_pending - outgoing_pending

    @Model.calculate("current_qty", "maximum_qty", "quantity_multiple")
    async def compute_suggested_qty(self):
        """Compute suggested replenishment quantity."""
        for record in self:
            await record.compute_current_qty()

            if record.current_qty >= record.minimum_qty:
                record.suggested_qty = 0
                continue

            # Calculate quantity needed to reach maximum
            needed = record.maximum_qty - record.current_qty

            # Round up to quantity multiple
            if record.quantity_multiple and record.quantity_multiple > 0:
                import math

                record.suggested_qty = math.ceil(needed / record.quantity_multiple) * record.quantity_multiple
            else:
                record.suggested_qty = needed

    @Model.calculate()
    async def compute_show_replenishment_method(self):
        """Show replenishment method field only if multi-location or multi-warehouse is enabled."""
        env = env_ctx.get()
        Configuration = get_model("Configuration")
        multi_locations = await Configuration.get_config("inventory_use_multi_locations") or False
        multi_warehouses = await Configuration.get_config("inventory_use_multi_warehouses") or False
        for record in self:
            record.show_replenishment_method = multi_locations or multi_warehouses

    @Model.ui_effect("location")
    async def on_location_change(self):
        """Set warehouse from location."""
        if self.location:
            await self.fetch_related("location")
            await self.location.fetch_related("warehouse")
            if self.location.warehouse:
                self.warehouse = self.location.warehouse

    @Model.validate("minimum_qty", "maximum_qty")
    async def validate_quantities(self):
        if self.minimum_qty < 0:
            raise UserError("Minimum quantity cannot be negative.")
        if self.maximum_qty < 0:
            raise UserError("Maximum quantity cannot be negative.")
        if self.maximum_qty < self.minimum_qty:
            raise UserError("Maximum quantity must be greater than or equal to minimum quantity.")

    async def run_scheduled_replenishment(cls):
        """Cron job: process active replenishment rules."""
        rules = await cls.filter(active=True).all()
        created_count = 0

        for rule in rules:
            await rule.compute_suggested_qty()
            if rule.suggested_qty > 0:
                await rule.action_run_replenishment()
                created_count += 1

        return created_count

    async def action_run_replenishment(self):
        """Generate the replenishment via the chosen method.

        - Transfer:    internal transfer from `source_location` (legacy path).
        - Buy/Manufacture: dispatch through the same Supply route machinery
          used for "On Order" demand. Resolves the product's Supply route
          with a matching action step and runs `_dispatch_supply_action`.
        """
        await self.compute_suggested_qty()

        if self.suggested_qty <= 0:
            return None

        if self.replenish_method == "Transfer":
            return await self._create_transfer()

        return await self._dispatch_via_supply_route(self.replenish_method)

    async def _dispatch_via_supply_route(self, action):
        """Find a Supply route step matching `action` and run the procurement.

        Creates a stub Transfer that serves as the demand context for
        `Transfer._dispatch_supply_action`. The stub has a single TransferPlan
        for the suggested qty and never gets confirmed — it exists purely to
        carry warehouse / company / origin into the procurement handlers.
        """
        await self.fetch_related("product_variant", "location", "warehouse")
        await self.product_variant.fetch_related("product")
        product = self.product_variant.product
        if not product:
            raise UserError("Product is missing on this replenishment rule.")

        await product.fetch_related("routes")
        supply_routes = [r for r in (product.routes or []) if r.route_type == "Supply" and r.active]
        if not supply_routes:
            raise UserError(
                f"Product '{product.name}' has no Supply route assigned. "
                f"Assign one in the product's Inventory tab to enable {action} replenishment."
            )

        # Find the first route with a step matching the requested action
        matching_step = None
        for route in sorted(supply_routes, key=lambda r: r.sequence or 0):
            steps = await route.get_applicable_steps(product=product)
            for step in steps:
                if step.action == action:
                    matching_step = step
                    break
            if matching_step:
                break

        if not matching_step:
            raise UserError(f"No Supply route step with action '{action}' found for product '{product.name}'.")

        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")

        transfer_type = await TransferType.get_internal_transfer_type(warehouse=self.warehouse)
        if not transfer_type:
            raise UserError("Internal transfer type not found.")

        await self.product_variant.get_display_name()
        stub = await Transfer.create(
            transfer_type=transfer_type,
            warehouse=self.warehouse,
            source_location=self.source_location or self.location,
            dest_location=self.location,
            origin=f"Replenishment for {self.product_variant.display_name}",
        )
        plan = await TransferPlan.create(
            transfer=stub,
            product_variant=self.product_variant,
            quantity=self.suggested_qty,
            uom=self.uom,
        )

        await stub._dispatch_supply_action(matching_step, product, [plan])
        return stub

    async def _create_transfer(self):
        """Create an internal transfer for replenishment."""
        env = env_ctx.get()

        if not self.source_location:
            raise UserError("Source location is required for transfer replenishment.")

        await self.fetch_related("source_location", "product_variant", "location")

        # Check availability at source location before creating transfer
        StockLevel = get_model("StockLevel")
        StockReservation = get_model("StockReservation")

        source_available = (
            await StockLevel.filter(
                product_variant=self.product_variant,
                location=self.source_location,
            ).sum("quantity")
            or 0
        )

        # Query StockReservation directly (reserved_quantity is computed, not stored)
        reserved_total = (
            await StockReservation.filter(
                product_variant=self.product_variant,
                location=self.source_location,
                state__in=["Reserved", "Partially Consumed"],
            ).sum("quantity")
            or 0
        )

        consumed_total = (
            await StockReservation.filter(
                product_variant=self.product_variant,
                location=self.source_location,
                state__in=["Reserved", "Partially Consumed"],
            ).sum("quantity_consumed")
            or 0
        )

        source_reserved = reserved_total - consumed_total

        available_qty = source_available - source_reserved

        if available_qty <= 0:
            await self.product_variant.get_display_name()
            raise UserError(
                f"No available stock of '{self.product_variant.display_name}' at "
                f"source location '{self.source_location.complete_name}'. "
                "Cannot create replenishment transfer."
            )

        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")

        # Get internal transfer type
        transfer_type = await TransferType.get_internal_transfer_type(warehouse=self.warehouse)
        if not transfer_type:
            raise UserError("Internal transfer type not found.")

        # Create transfer
        await self.product_variant.get_display_name()
        transfer = await Transfer.create(
            transfer_type=transfer_type,
            warehouse=self.warehouse,
            source_location=self.source_location,
            dest_location=self.location,
            origin=f"Replenishment for {self.product_variant.display_name}",
        )

        # Add plan
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.product_variant,
            quantity=self.suggested_qty,
        )

        return transfer
