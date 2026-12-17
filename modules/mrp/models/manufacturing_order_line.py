# SPDX-License-Identifier: Apache-2.0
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
    # The component's own unit unless one is given (a bill line carries its own) — on
    # every path, not only when a component is picked on the form (`compute_uom`).
    uom = ManyToOne(
        "UoM",
        related_name="manufacturing_order_lines",
        description="Unit of Measure",
        on_delete="RESTRICT",
        calculate="compute_uom",
        store=True,
        readonly=False,
    )

    # Which routing step consumes this component. Carried from the BoM line; when set,
    # the component is attributed to that operation's work order so the operator at
    # that station sees (and records) only their own materials.
    operation = ManyToOne(
        "BomOperation",
        related_name="manufacturing_order_lines",
        description="Consumed in Operation",
        on_delete="SET NULL",
        hint="Leave empty for components consumed against the order as a whole.",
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

    # Whether any route can actually supply a component. Without it the Route column showed
    # even when its picker was empty — a choice the user cannot make. Mirrors
    # SaleOrderLine.has_line_routes and Product.has_supply_routes.
    has_component_routes = Boolean(
        calculate="compute_has_component_routes",
        store=False,
        description="Has Selectable Routes",
    )

    @Model.calculate()
    async def compute_has_component_routes(self):
        Route = get_model("Route")
        count = await Route.filter(active=True, route_type="Supply").count()
        for record in self:
            record.has_component_routes = count > 0

    # Can the order's warehouse supply this component? The breakdown behind the line's stock
    # indicator — the same payload, from the same calculation, as a quote's lines
    # (`Warehouse.stock_availability`). Null for an unstocked component, so the icon hides.
    stock_summary = JSON(
        calculate="compute_stock_summary",
        store=False,
        description="Availability",
        hint="Available, on hand, reserved and incoming stock of this component at the order's "
             "warehouse, and when more is expected if it is short.",
    )

    @Model.calculate(
        "product_variant",
        "quantity",
        "uom",
        "manufacturing_order",
        "manufacturing_order__warehouse",
    )
    async def compute_stock_summary(self):
        """Whether the order's warehouse can supply each component, for the whole grid at
        once. Positional, so it answers for an unsaved order too (its rows have no ids) —
        which is when the planner is deciding whether to raise it at all."""
        lines = list(self)
        await self.fetch_related("product_variant", "uom", "manufacturing_order", "manufacturing_order__warehouse")
        answers = await get_model("Warehouse").stock_availability(
            [
                (
                    line.product_variant,
                    line.quantity,
                    line.uom,
                    line.manufacturing_order.warehouse if line.manufacturing_order else None,
                )
                for line in lines
            ]
        )
        for line, answer in zip(lines, answers):
            line.stock_summary = answer[1] if answer else None

    @Model.calculate("product_variant")
    async def compute_uom(self):
        """The unit came from the component, so it goes when the component does."""
        await self.fetch_related(
            "product_variant", "product_variant__product", "product_variant__product__uom"
        )
        for line in self:
            product = line.product_variant.product if line.product_variant else None
            if not line.product_variant:
                line.uom = None
            else:
                line.uom = product.uom if product and product.uom else line.uom

    @Model.validate("consumed_qty")
    async def validate_consumed_qty(self):
        if (self.consumed_qty) < 0:
            raise UserError("Consumed quantity cannot be negative.")
