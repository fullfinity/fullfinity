import math

from fullfinity.engine.base import *
from fullfinity.engine.core.models.action_builder import get_action


class ProductVariantInventory(Model):
    """
    Extend core ProductVariant with inventory-specific fields.
    Stock is tracked at the variant level using StockLevels.
    """

    __inherit__ = "ProductVariant"

    # Stock quantities (per variant)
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

    # Inventory fields from product template (via related_field)
    tracking = Selection(
        choices=["None", "Lot", "Serial"],
        description="Tracking",
        related_field="product__tracking",
        store=False,
        readonly=False,
    )

    use_expiration_dates = Boolean(
        default=False,
        description="Expiration Dates",
        related_field="product__use_expiration_dates",
        store=False,
        readonly=False,
    )

    procurement_trigger = Selection(
        choices=["To Stock", "On Order"],
        description="Procurement",
        related_field="product__procurement_trigger",
        store=False,
        readonly=False,
    )

    # Logistics fields from product template
    weight_uom = ManyToOne(
        "UoM",
        related_name="product_variants_weight",
        description="Weight UoM",
        on_delete="SET NULL",
        related_field="product__weight_uom",
        store=False,
        readonly=False,
    )
    product_length = Float(
        description="Length",
        related_field="product__product_length",
        store=False,
        readonly=False,
    )
    product_width = Float(
        description="Width",
        related_field="product__product_width",
        store=False,
        readonly=False,
    )
    product_height = Float(
        description="Height",
        related_field="product__product_height",
        store=False,
        readonly=False,
    )
    dimension_uom = ManyToOne(
        "UoM",
        related_name="product_variants_dimension",
        description="Dimension UoM",
        on_delete="SET NULL",
        related_field="product__dimension_uom",
        store=False,
        readonly=False,
    )

    # Supply routes from product template (M2M via FkProductRoute)
    routes = ManyToMany(
        "Route",
        related_name="product_variants_routes",
        description="Supply Method",
        related_field="product__routes",
        store=False,
        readonly=False,
    )

    # Whether any supply routes exist (for UI visibility)
    has_supply_routes = Boolean(
        default=False,
        description="Has Supply Routes",
        related_field="product__has_supply_routes",
        store=False,
    )

    # Human-readable summary of the template's Supply route actions
    replenish_methods_summary = Char(
        max_length=255,
        description="Replenish Methods",
        related_field="product__replenish_methods_summary",
        store=False,
    )

    # Packaging from product template (O2M via ProductPackaging)
    packagings = OneToMany(
        "ProductPackaging",
        related_name="product",
        description="Packaging",
        related_field="product__packagings",
        store=False,
        readonly=False,
    )

    # Route fields from product template
    reception_route = ManyToOne(
        "Route",
        related_name="product_variants_reception",
        description="Reception Route",
        on_delete="SET NULL",
        related_field="product__reception_route",
        store=False,
        readonly=False,
    )
    delivery_route = ManyToOne(
        "Route",
        related_name="product_variants_delivery",
        description="Delivery Route",
        on_delete="SET NULL",
        related_field="product__delivery_route",
        store=False,
        readonly=False,
    )

    async def compute_stock_quantities(self):
        """Compute stock quantities from stock levels for this variant.

        Uses database aggregation instead of loading all stock levels to avoid
        N+1 query performance issues and memory overhead.

        For kit product variants, computes virtual stock from component availability.
        """
        await self.fetch_related("product")
        if self.product and self.product.is_kit:
            return await self._compute_kit_variant_stock()

        StockLevel = get_model("StockLevel")
        StockReservation = get_model("StockReservation")

        # Use database aggregation for efficiency
        total_on_hand = await StockLevel.filter(product_variant=self).sum("quantity") or 0

        # Query StockReservation directly (reserved_quantity is computed, not stored)
        reserved_total = (
            await StockReservation.filter(product_variant=self, state__in=["Reserved", "Partially Consumed"]).sum(
                "quantity"
            )
            or 0
        )

        consumed_total = (
            await StockReservation.filter(product_variant=self, state__in=["Reserved", "Partially Consumed"]).sum(
                "quantity_consumed"
            )
            or 0
        )

        total_reserved = reserved_total - consumed_total

        self.qty_on_hand = total_on_hand
        self.qty_available = total_on_hand - total_reserved

    async def _compute_kit_variant_stock(self):
        """Compute virtual stock for a kit variant from component availability.

        Uses recursive BOM flattening to handle nested kits.
        """
        Bom = get_model("Bom")
        StockLevel = get_model("StockLevel")
        StockReservation = get_model("StockReservation")

        bom = await Bom.find_bom(product=self.product, product_variant=self, type="Kit")

        if not bom:
            self.qty_on_hand = 0
            self.qty_available = 0
            return

        components = await bom.get_flattened_components()

        if not components:
            self.qty_on_hand = 0
            self.qty_available = 0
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

    async def action_view_stock(self):
        """View stock levels for this product variant."""
        return await get_action(
            identifier="stock_level_action",
            global_filter=f"Q(product_variant__id={self.id})",
        )

    async def action_view_incoming(self):
        """View pending incoming transfers for this product variant."""
        TransferLine = get_model("TransferLine")
        TransferPlan = get_model("TransferPlan")

        # Get transfer IDs from lines (for confirmed transfers)
        line_transfer_ids = (
            await TransferLine.filter(
                product_variant=self,
                transfer__state__in=["Waiting", "Ready", "In Progress"],
                transfer__transfer_type__move_type__in=["Receipt", "Internal"],
            )
            .values_list("transfer_id", flat=True)
            .all()
        )

        # Get transfer IDs from plans (for draft transfers)
        plan_transfer_ids = (
            await TransferPlan.filter(
                product_variant=self,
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
        """View pending outgoing transfers for this product variant."""
        TransferLine = get_model("TransferLine")
        TransferPlan = get_model("TransferPlan")

        # Get transfer IDs from lines (for confirmed transfers)
        line_transfer_ids = (
            await TransferLine.filter(
                product_variant=self,
                transfer__state__in=["Waiting", "Ready", "In Progress"],
                transfer__transfer_type__move_type__in=["Delivery", "Internal"],
            )
            .values_list("transfer_id", flat=True)
            .all()
        )

        # Get transfer IDs from plans (for draft transfers)
        plan_transfer_ids = (
            await TransferPlan.filter(
                product_variant=self,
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
