import math

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.core.models.action_builder import get_action


class ProductInventory(Model):
    """Extend Product model with inventory-specific fields."""

    __inherit__ = "Product"

    # Kit (computed from BOM existence, stored for performance)
    is_kit = Boolean(
        default=False,
        description="Is a Kit",
        hint="Kit products are bundles that explode into components at delivery. They are never stocked directly.",
        calculate="compute_is_kit",
        store=True,
    )

    bom_count = Integer(
        default=0,
        description="BoM Count",
        calculate="compute_bom_count",
        store=False,
    )

    # Maintained weighted-average cost (AVCO). Updated in the write path each
    # time a valuation layer is created, so cost reads don't have to sum the
    # whole layer history every time. The immutable CostLayers remain the source
    # of truth; this is a derived, drift-free cache (always recomputed from them).
    average_cost = Monetary(
        default=0.0,
        description="Average Cost",
        currency_field="currency",
        hint="Weighted-average unit cost, maintained from valuation layers.",
    )

    # Stock tracking
    tracking = Selection(
        choices=["None", "Lot", "Serial"],
        default="None",
        max_length=20,
        description="Tracking",
        hint="None: No lot tracking. Lot: Track by lot number. Serial: Track unique serial numbers.",
    )
    use_expiration_dates = Boolean(
        default=False,
        description="Expiration Dates",
        hint="Track expiration, manufacturing, alert and removal dates on lots for this product.",
    )

    # Procurement trigger
    procurement_trigger = Selection(
        choices=["To Stock", "On Order"],
        default="To Stock",
        description="Procurement",
        hint="To Stock: Replenish using reorder rules. On Order: Automatically procure when demand is created.",
    )

    # Route overrides (override warehouse defaults for this product)
    reception_route = ManyToOne(
        "Route",
        related_name="products_reception",
        description="Reception Route",
        on_delete="SET NULL",
        hint="Override warehouse reception route for this product.",
    )
    delivery_route = ManyToOne(
        "Route",
        related_name="products_delivery",
        description="Delivery Route",
        on_delete="SET NULL",
        hint="Override warehouse delivery route for this product.",
    )

    # Whether any supply routes exist (for UI visibility)
    has_supply_routes = Boolean(
        default=False,
        description="Has Supply Routes",
        calculate="compute_has_supply_routes",
        store=False,
    )

    # Human-readable summary of Supply route actions assigned to this product.
    # Lets users verify the procurement setup at a glance ("Buy from Acme;
    # else Manufacture") without navigating into the Routes form.
    replenish_methods_summary = Char(
        max_length=255,
        description="Replenish Methods",
        calculate="compute_replenish_methods_summary",
        store=False,
    )

    # Logistics / Shipping
    weight = Float(
        default=0.0,
        precision=3,
        description="Weight",
        hint="Product weight for shipping calculations",
        suffix_field="weight_uom",
    )
    weight_uom = ManyToOne(
        "UoM",
        related_name="products_weight",
        description="Weight UoM",
        on_delete="SET NULL",
        hint="Unit of measure for weight (e.g., kg, lb)",
    )
    product_length = Float(
        default=0.0,
        precision=2,
        description="Length",
        suffix_field="dimension_uom",
    )
    product_width = Float(
        default=0.0,
        precision=2,
        description="Width",
        suffix_field="dimension_uom",
    )
    product_height = Float(
        default=0.0,
        precision=2,
        description="Height",
        suffix_field="dimension_uom",
    )
    dimension_uom = ManyToOne(
        "UoM",
        related_name="products_dimension",
        description="Dimension UoM",
        on_delete="SET NULL",
        hint="Unit of measure for dimensions (e.g., cm, in)",
    )
    volume = Float(
        default=0.0,
        precision=4,
        description="Volume",
        calculate="compute_volume",
        store=True,
        hint="Computed from length × width × height",
        suffix_field="volume_uom_label",
    )
    volume_uom_label = Char(
        max_length=20,
        description="Volume UoM",
        calculate="compute_volume_uom_label",
        store=False,
    )

    # Stock quantities (computed)
    qty_on_hand = Float(
        default=0.0,
        precision="uom__rounding",
        description="On Hand",
        calculate="compute_stock_quantities",
        store=False,
        suffix_field="uom",
    )
    qty_available = Float(
        default=0.0,
        precision="uom__rounding",
        description="Available",
        calculate="compute_stock_quantities",
        store=False,
        suffix_field="uom",
    )
    qty_incoming = Float(
        default=0.0,
        precision="uom__rounding",
        description="Incoming",
        calculate="compute_stock_quantities",
        store=False,
        suffix_field="uom",
    )
    qty_outgoing = Float(
        default=0.0,
        precision="uom__rounding",
        description="Outgoing",
        calculate="compute_stock_quantities",
        store=False,
        suffix_field="uom",
    )

    @Model.calculate()
    async def compute_has_supply_routes(self):
        Route = get_model("Route")
        count = await Route.filter(
            route_type="Supply",
            applies_to_product=True,
            active=True,
        ).count()
        for record in self:
            record.has_supply_routes = count > 0

    @Model.calculate("routes")
    async def compute_replenish_methods_summary(self):
        """Summarize this product's Supply routes as 'RouteName (Action, Action); ...'."""
        for record in self:
            await record.fetch_related("routes")
            supply_routes = sorted(
                [r for r in (record.routes or []) if r.route_type == "Supply" and r.active],
                key=lambda r: r.sequence or 0,
            )
            if not supply_routes:
                record.replenish_methods_summary = ""
                continue
            parts = []
            for route in supply_routes:
                await route.fetch_related("steps")
                actions = [s.action for s in (route.steps or []) if s.action in ("Buy", "Manufacture", "Pull", "Push")]
                if actions:
                    parts.append(f"{route.name} ({', '.join(actions)})")
                else:
                    parts.append(route.name)
            record.replenish_methods_summary = "; ".join(parts)

    @Model.validate("procurement_trigger", "routes")
    async def validate_on_order_supply_route(self):
        """'On Order' requires at least one active Supply route so that
        procurement can actually resolve when demand is created. Catch the
        misconfiguration at save time, not at SO confirm time."""
        if self.procurement_trigger != "On Order":
            return
        await self.fetch_related("routes")
        has_supply = any((r.route_type == "Supply" and r.active) for r in (self.routes or []))
        if not has_supply:
            raise UserError(
                f"Product '{self.name}' is set to 'On Order' but has no active Supply route. "
                f"Assign a Supply route (Buy / Manufacture / Transfer) in the Inventory tab, "
                f"or change Procurement to 'To Stock'."
            )

    @Model.calculate("dimension_uom")
    async def compute_volume_uom_label(self):
        for record in self:
            await record.fetch_related("dimension_uom")
            if record.dimension_uom:
                record.volume_uom_label = f"{record.dimension_uom.name}³"
            else:
                record.volume_uom_label = ""

    @Model.calculate("product_length", "product_width", "product_height")
    async def compute_volume(self):
        for record in self:
            if record.product_length and record.product_width and record.product_height:
                record.volume = record.product_length * record.product_width * record.product_height
            else:
                record.volume = 0

    @Model.calculate("boms", "boms__type", "boms__active")
    async def compute_is_kit(self):
        """Check if product has an active Kit-type BOM."""
        env = env_ctx.get()
        Bom = get_model("Bom")
        for record in self:
            if not record.id:
                record.is_kit = False
                continue
            count = await Bom.filter(product=record, type="Kit", active=True).count()
            record.is_kit = count > 0

    @Model.calculate()
    async def compute_bom_count(self):
        """Count active BOMs for this product."""
        env = env_ctx.get()
        Bom = get_model("Bom")
        for record in self:
            if not record.id:
                record.bom_count = 0
                continue
            record.bom_count = await Bom.filter(product=record, active=True).count()

    async def compute_stock_quantities(self):
        """
        Compute stock quantities by aggregating from all active variants' stock levels.
        Stock is tracked at variant level, so we sum across variants.

        For kit products, computes virtual stock based on component availability:
        qty = floor(min(component_available / component_kit_qty)) across all components.

        This method uses efficient database aggregation instead of loading all stock levels.
        """
        if self.is_kit:
            return await self._compute_kit_stock_quantities()

        env = env_ctx.get()
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")
        TransferLine = get_model("TransferLine")
        StockReservation = get_model("StockReservation")

        # Get all active variant IDs for this product
        variant_ids = await ProductVariant.filter(product=self, active=True).values_list("id", flat=True).all()

        if not variant_ids:
            self.qty_on_hand = 0
            self.qty_available = 0
            self.qty_incoming = 0
            self.qty_outgoing = 0
            return

        # Use database aggregation for on-hand quantity
        total_on_hand = await StockLevel.filter(product_variant__in=variant_ids).sum("quantity") or 0

        # Query StockReservation directly (reserved_quantity is computed, not stored)
        reserved_total = (
            await StockReservation.filter(
                product_variant__in=variant_ids, state__in=["Reserved", "Partially Consumed"]
            ).sum("quantity")
            or 0
        )

        consumed_total = (
            await StockReservation.filter(
                product_variant__in=variant_ids, state__in=["Reserved", "Partially Consumed"]
            ).sum("quantity_consumed")
            or 0
        )

        total_reserved = reserved_total - consumed_total

        self.qty_on_hand = total_on_hand
        self.qty_available = total_on_hand - total_reserved

        # Compute incoming from pending receipts/transfers
        pending_states = ["Draft", "Waiting", "Ready", "In Progress"]

        # Incoming: transfers TO any location (receipts, internal in)
        incoming_planned = (
            await TransferLine.filter(
                product_variant__in=variant_ids,
                transfer__state__in=pending_states,
                transfer__transfer_type__move_type__in=["Receipt", "Internal"],
            ).sum("planned_qty")
            or 0
        )

        incoming_done = (
            await TransferLine.filter(
                product_variant__in=variant_ids,
                transfer__state__in=pending_states,
                transfer__transfer_type__move_type__in=["Receipt", "Internal"],
            ).sum("done_qty")
            or 0
        )

        self.qty_incoming = incoming_planned - incoming_done

        # Outgoing: transfers FROM any location (deliveries, internal out)
        outgoing_planned = (
            await TransferLine.filter(
                product_variant__in=variant_ids,
                transfer__state__in=pending_states,
                transfer__transfer_type__move_type__in=["Delivery", "Internal"],
            ).sum("planned_qty")
            or 0
        )

        outgoing_done = (
            await TransferLine.filter(
                product_variant__in=variant_ids,
                transfer__state__in=pending_states,
                transfer__transfer_type__move_type__in=["Delivery", "Internal"],
            ).sum("done_qty")
            or 0
        )

        self.qty_outgoing = outgoing_planned - outgoing_done

    async def _compute_kit_stock_quantities(self):
        """Compute virtual stock for kit products from component availability.

        Uses recursive BOM flattening to handle nested kits.
        """
        env = env_ctx.get()
        Bom = get_model("Bom")
        StockLevel = get_model("StockLevel")
        StockReservation = get_model("StockReservation")

        bom = await Bom.filter(product=self, type="Kit", active=True).first()

        if not bom:
            self.qty_on_hand = 0
            self.qty_available = 0
            self.qty_incoming = 0
            self.qty_outgoing = 0
            return

        components = await bom.get_flattened_components()

        if not components:
            self.qty_on_hand = 0
            self.qty_available = 0
            self.qty_incoming = 0
            self.qty_outgoing = 0
            return

        min_on_hand = float("inf")
        min_available = float("inf")

        for variant_id, qty_per_unit in components.items():
            if qty_per_unit <= 0:
                continue

            on_hand = await StockLevel.filter(product_variant=variant_id).sum("quantity") or 0

            reserved = (
                await StockReservation.filter(
                    product_variant=variant_id,
                    state__in=["Reserved", "Partially Consumed"],
                ).sum("quantity")
                or 0
            )

            consumed = (
                await StockReservation.filter(
                    product_variant=variant_id,
                    state__in=["Reserved", "Partially Consumed"],
                ).sum("quantity_consumed")
                or 0
            )

            available = on_hand - (reserved - consumed)

            min_on_hand = min(min_on_hand, on_hand / qty_per_unit)
            min_available = min(min_available, available / qty_per_unit)

        self.qty_on_hand = max(0, math.floor(min_on_hand)) if min_on_hand != float("inf") else 0
        self.qty_available = max(0, math.floor(min_available)) if min_available != float("inf") else 0
        self.qty_incoming = 0
        self.qty_outgoing = 0

    async def action_view_boms(self):
        """Open list of BOMs for this product."""
        return await get_action(
            identifier="bom_action",
            global_filter=f"Q(product__id__eq={self.id})",
        )

    async def get_costing_method(self):
        """Get the costing method from the product's category."""
        await self.fetch_related("category")
        if self.category:
            return self.category.costing_method or "Standard"
        return "Standard"

    async def get_cost(self):
        """
        Get the effective cost for this product based on category costing method.

        - Standard: Returns cost_price (fixed cost set by user)
        - Average: Computes weighted average from CostLayers
        - FIFO: Returns oldest layer's unit_cost (next to be consumed)

        CostLayer is the source of truth for Average and FIFO costing.
        """
        costing_method = await self.get_costing_method()

        if costing_method == "Standard":
            return self.cost_price or 0

        # Average is maintained in the write path on `average_cost` (see
        # recompute_average_cost), so reads are O(1). Fall back to a layer
        # recompute only when it hasn't been populated yet (e.g. legacy data
        # created before this field existed) — the next incoming move persists it.
        if costing_method == "Average":
            if self.average_cost:
                return self.average_cost
            computed = await self._compute_average_from_layers()
            return computed if computed is not None else (self.cost_price or 0)

        # FIFO: oldest unconsumed layer's unit cost (next to be consumed)
        env = env_ctx.get()
        CostLayer = get_model("CostLayer")
        ProductVariant = get_model("ProductVariant")

        variant_ids = await ProductVariant.filter(product=self, active=True).values_list("id", flat=True).all()

        if not variant_ids:
            return self.cost_price or 0

        oldest_layer = (
            await CostLayer.filter(
                product_variant__in=variant_ids,
                remaining_qty__gt=0,
            )
            .order_by("valuation_date ASC", "id ASC")
            .first()
        )

        if oldest_layer:
            return oldest_layer.unit_cost
        return self.cost_price or 0

    async def _compute_average_from_layers(self):
        """Weighted-average unit cost across this product's variants' layers.

        Sum(total_cost) / Sum(quantity) over every layer — outgoing layers carry
        negative quantity at the cost-at-consumption, so this nets out correctly.
        Returns None when there are no layers (caller falls back to cost_price).
        """
        CostLayer = get_model("CostLayer")
        ProductVariant = get_model("ProductVariant")

        variant_ids = await ProductVariant.filter(product=self, active=True).values_list("id", flat=True).all()
        if not variant_ids:
            return None

        layers = await CostLayer.filter(product_variant__in=variant_ids).all()
        if not layers:
            return None

        total_value = sum(layer.total_cost or 0 for layer in layers)
        total_qty = sum(layer.quantity or 0 for layer in layers)
        if total_qty > 0:
            return round(total_value / total_qty, 4)
        return None

    async def recompute_average_cost(self):
        """Refresh the maintained `average_cost` from the valuation layers.

        Called from the cost-layer write path (CostLayer.create_layers_for_move)
        for Average-costed products. Recomputing from the immutable layers keeps
        the cached value drift-free while moving the work off the read path.
        """
        computed = await self._compute_average_from_layers()
        if computed is None:
            return
        if self.average_cost != computed:
            await self.update(average_cost=computed)

    async def action_view_stock(self):
        """View stock levels for this product's variants."""
        env = env_ctx.get()
        ProductVariant = get_model("ProductVariant")

        # Get all variant IDs for this product
        variant_ids = await ProductVariant.filter(product=self, active=True).values_list("id", flat=True).all()

        if not variant_ids:
            return await get_action(identifier="stock_level_action")

        # Filter stock levels by product variants
        ids_str = ",".join(str(id) for id in variant_ids)
        return await get_action(
            identifier="stock_level_action",
            global_filter=f"Q(product_variant__id__in=[{ids_str}])",
        )

    async def action_view_incoming(self):
        """View pending incoming transfers for this product."""
        env = env_ctx.get()
        ProductVariant = get_model("ProductVariant")
        TransferLine = get_model("TransferLine")
        TransferPlan = get_model("TransferPlan")

        # Get all variant IDs for this product
        variant_ids = await ProductVariant.filter(product=self, active=True).values_list("id", flat=True).all()

        if not variant_ids:
            # No variants - show empty result
            return await get_action(
                identifier="receipt_transfer_action",
                global_filter="Q(id__eq=-1)",
            )

        # Get transfer IDs from lines (for confirmed transfers)
        line_transfer_ids = (
            await TransferLine.filter(
                product_variant__in=variant_ids,
                transfer__state__in=["Waiting", "Ready", "In Progress"],
                transfer__transfer_type__move_type__in=["Receipt", "Internal"],
            )
            .values_list("transfer_id", flat=True)
            .all()
        )

        # Get transfer IDs from plans (for draft transfers)
        plan_transfer_ids = (
            await TransferPlan.filter(
                product_variant__in=variant_ids,
                transfer__state__eq="Draft",
                transfer__transfer_type__move_type__in=["Receipt", "Internal"],
            )
            .values_list("transfer_id", flat=True)
            .all()
        )

        # Combine and dedupe
        transfer_ids = list(set(line_transfer_ids + plan_transfer_ids))

        if not transfer_ids:
            # No matching transfers - show empty result
            return await get_action(
                identifier="receipt_transfer_action",
                global_filter="Q(id__eq=-1)",
            )

        return await get_action(
            identifier="transfer_action",
            global_filter=f"Q(id__in={list(transfer_ids)})",
        )

    async def action_view_outgoing(self):
        """View pending outgoing transfers for this product."""
        env = env_ctx.get()
        ProductVariant = get_model("ProductVariant")
        TransferLine = get_model("TransferLine")
        TransferPlan = get_model("TransferPlan")

        # Get all variant IDs for this product
        variant_ids = await ProductVariant.filter(product=self, active=True).values_list("id", flat=True).all()

        if not variant_ids:
            # No variants - show empty result
            return await get_action(
                identifier="delivery_transfer_action",
                global_filter="Q(id__eq=-1)",
            )

        # Get transfer IDs from lines (for confirmed transfers)
        line_transfer_ids = (
            await TransferLine.filter(
                product_variant__in=variant_ids,
                transfer__state__in=["Waiting", "Ready", "In Progress"],
                transfer__transfer_type__move_type__in=["Delivery", "Internal"],
            )
            .values_list("transfer_id", flat=True)
            .all()
        )

        # Get transfer IDs from plans (for draft transfers)
        plan_transfer_ids = (
            await TransferPlan.filter(
                product_variant__in=variant_ids,
                transfer__state__eq="Draft",
                transfer__transfer_type__move_type__in=["Delivery", "Internal"],
            )
            .values_list("transfer_id", flat=True)
            .all()
        )

        # Combine and dedupe
        transfer_ids = list(set(line_transfer_ids + plan_transfer_ids))

        if not transfer_ids:
            # No matching transfers - show empty result
            return await get_action(
                identifier="delivery_transfer_action",
                global_filter="Q(id__eq=-1)",
            )

        return await get_action(
            identifier="transfer_action",
            global_filter=f"Q(id__in={list(transfer_ids)})",
        )
