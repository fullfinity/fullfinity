from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class ManufacturingOrderLine(Model):
    """
    Manufacturing Order Line - component to consume.

    The user-facing record for component demand and consumption.
    BOM populates initial lines, but users can add, remove, or edit.
    On produce, TransferMove.record() is called for each line.
    """

    _verbose_name = "Component"
    _name_field = "product_variant"
    _order_by = ["sequence ASC", "id ASC"]

    manufacturing_order = ManyToOne(
        "ManufacturingOrder",
        related_name="lines",
        required=True,
        description="Manufacturing Order",
        on_delete="CASCADE",
    )
    sequence = Integer(default=10, description="Sequence")

    product_variant = ManyToOne(
        "ProductVariant",
        related_name="manufacturing_order_lines",
        required=True,
        description="Component",
        on_delete="RESTRICT",
    )

    quantity = Float(
        default=0.0,
        description="Required Qty",
        precision="uom__rounding",
        suffix_field="uom",
    )
    consumed_qty = Float(
        default=0.0,
        description="Consumed Qty",
        precision="uom__rounding",
        suffix_field="uom",
    )
    uom = ManyToOne(
        "UoM",
        related_name="manufacturing_order_lines",
        description="Unit of Measure",
        on_delete="RESTRICT",
    )

    # Lot for tracked components (user picks which lot to consume from)
    lot = ManyToOne(
        "Lot",
        related_name="manufacturing_order_lines",
        description="Lot/Serial",
        on_delete="SET NULL",
    )

    # Per-line route override for component procurement. Use to force a
    # specific sourcing path (e.g. buy this component from a specific vendor)
    # even when the product's default route would do something else.
    route = ManyToOne(
        "Route",
        related_name="manufacturing_order_lines",
        description="Route",
        on_delete="SET NULL",
        hint="Override the default route used when this component is procured.",
    )

    # Availability (computed from stock)
    available_qty = Float(
        default=0.0,
        description="Available Qty",
        calculate="compute_available_qty",
        store=False,
        precision="uom__rounding",
        suffix_field="uom",
    )

    @Model.calculate()
    async def compute_available_qty(self):
        """Compute available stock for this component."""
        for record in self:
            if not record.product_variant:
                record.available_qty = 0
                continue

            await record.fetch_related("manufacturing_order", "product_variant")
            mo = record.manufacturing_order
            if not mo:
                record.available_qty = 0
                continue

            await mo.fetch_related("source_location")
            if not mo.source_location:
                record.available_qty = 0
                continue

            StockLevel = get_model("StockLevel")
            StockReservation = get_model("StockReservation")

            on_hand = (
                await StockLevel.filter(
                    product_variant=record.product_variant,
                    location=mo.source_location,
                ).sum("quantity")
                or 0
            )

            reserved = (
                await StockReservation.filter(
                    product_variant=record.product_variant,
                    location=mo.source_location,
                    state="Active",
                ).sum("quantity")
                or 0
            )

            record.available_qty = max(0, on_hand - reserved)

    @Model.ui_effect("product_variant")
    async def on_product_variant_change(self):
        """Set UoM from product when component is selected."""
        if self.product_variant:
            await self.fetch_related("product_variant")
            await self.product_variant.fetch_related("product")
            product = self.product_variant.product
            if product:
                await product.fetch_related("uom")
                if product.uom:
                    self.uom = product.uom

    @Model.validate("consumed_qty")
    async def validate_consumed_qty(self):
        if (self.consumed_qty or 0) < 0:
            raise UserError("Consumed quantity cannot be negative.")
