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
        """Free stock for this component at the order's source location.

        Free means on hand MINUS what other documents are already holding — the same
        arithmetic `StockLevel.reserved_quantity` does, and it has to be: a column that
        counts reserved stock as available says a component is there and then the order
        reserves nothing when it is confirmed. (It said exactly that for a long time: the
        reservation query asked for `state="Active"`, which is not one of this model's
        states, so it matched no rows and every reservation in the system was invisible
        here. A "Partially Consumed" hold keeps only its unconsumed remainder, hence the
        second sum.)

        Two grouped queries for the whole page rather than two per line — a manufacturing
        order's component list is exactly the case where "per record" multiplies, and the
        lines of one order all share a source location. Keyed by POSITION, not by `id`:
        the grid is computed for an unsaved order too, where every row's id is None.
        """
        records = [record for record in self]
        for record in records:
            record.available_qty = 0

        await self.fetch_related(
            "product_variant",
            "uom",
            "manufacturing_order",
            "manufacturing_order__source_location",
            "manufacturing_order__warehouse",
            "manufacturing_order__warehouse__location_stock",
        )
        scoped = {}
        for position, record in enumerate(records):
            mo = record.manufacturing_order
            if not record.product_variant or not mo:
                continue
            # On a NEW order the source location is not filled in until the record is
            # created (`ManufacturingOrder.create` stamps the warehouse's stock location),
            # and the grid is on screen well before that — so read the same fallback the
            # save is about to apply. Without it every row read "0 available" until the
            # first save, which is worse than advisory: it reads as "nothing is in stock".
            location = mo.source_location or (mo.warehouse and mo.warehouse.location_stock)
            if not location:
                continue
            scoped[position] = (record.product_variant.id, location.id)
        if not scoped:
            return

        variants = {variant for variant, _location in scoped.values()}
        locations = {location for _variant, location in scoped.values()}

        async def _totals(model_name, extra, aggregates):
            """{(variant, location): {alias: total}} for the whole page in one query."""
            rows = (
                await get_model(model_name)
                .filter(product_variant__in=list(variants), location__in=list(locations), **extra)
                .order_by()
                .annotate(**{alias: Sum(field) for alias, field in aggregates.items()})
                .group_by("product_variant__id", "location__id")
                .all()
            )
            return {
                (row["product_variant__id"], row["location__id"]): {
                    alias: (row.get(alias) or 0) for alias in aggregates
                }
                for row in rows
            }

        on_hand = await _totals("StockLevel", {}, {"on_hand": "quantity"})
        # The states that still HOLD stock, as everywhere else reservations are counted.
        held = await _totals(
            "StockReservation",
            {"state__in": ["Reserved", "Partially Consumed"]},
            {"held": "quantity", "used": "quantity_consumed"},
        )

        for position, record in enumerate(records):
            key = scoped.get(position)
            if not key:
                continue
            hold = held.get(key, {})
            reserved = (hold.get("held") or 0) - (hold.get("used") or 0)
            free = max(0, (on_hand.get(key, {}).get("on_hand") or 0) - reserved)
            # Stock arithmetic is in the VARIANT's stocking unit; this column is labelled with
            # the LINE's UoM (carried from the BoM, which may state grams of a product stocked
            # in kg). Report it in the unit it is labelled with, or it reads as a thousandfold
            # surplus sitting next to the demand it answers.
            record.available_qty = await record.product_variant.from_stock_uom(free, record.uom)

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
