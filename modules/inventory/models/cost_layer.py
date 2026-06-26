from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from datetime import datetime
from contextvars import ContextVar

# Internal flag: allows remaining_qty updates during FIFO consumption
_fifo_update_ctx: ContextVar[bool] = ContextVar("_fifo_update_ctx", default=False)


class CostLayer(Model):
    """
    Immutable cost layer for inventory costing.

    Positive quantity layers represent incoming stock.
    Negative quantity layers represent outgoing stock.
    """

    _verbose_name = "Cost Layer"
    _name_field = "product_variant"
    _order_by = ["valuation_date DESC", "id DESC"]

    valuation_date = Datetime(
        description="Valuation Date",
        required=True,
        default=lambda self: datetime.now(),
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="valuation_layers",
        required=True,
        description="Product",
        on_delete="RESTRICT",
    )
    product = ManyToOne(
        "Product",
        related_name="valuation_layers",
        description="Product",
        on_delete="RESTRICT",
        related_field="product_variant__product",
        store=False,
    )
    uom = ManyToOne(
        "UoM",
        related_name="valuation_layers",
        description="Unit of Measure",
        on_delete="RESTRICT",
    )
    location = ManyToOne(
        "Location",
        related_name="valuation_layers",
        description="Location",
        on_delete="RESTRICT",
    )
    lot = ManyToOne(
        "Lot",
        related_name="valuation_layers",
        description="Lot/Serial",
        on_delete="SET NULL",
    )
    quantity = Float(
        default=0.0,
        precision="uom__rounding",
        description="Quantity",
    )
    remaining_qty = Float(
        default=0.0,
        precision="uom__rounding",
        description="Remaining Quantity",
        hint="Remaining quantity for FIFO/FEFO consumption.",
    )
    unit_cost = Monetary(
        default=0.0,
        description="Unit Cost",
        currency_field="currency",
    )
    total_cost = Monetary(
        default=0.0,
        description="Total Cost",
        currency_field="currency",
        calculate="compute_total_cost",
        store=True,
    )
    move_type = Selection(
        choices=["Receipt", "Delivery", "Internal", "Adjustment", "Scrap"],
        required=True,
        max_length=20,
        description="Move Type",
    )
    transfer_move = ManyToOne(
        "TransferMove",
        related_name="valuation_layers",
        description="Transfer Move",
        on_delete="SET NULL",
    )
    transfer = ManyToOne(
        "Transfer",
        related_name="valuation_layers",
        description="Transfer",
        on_delete="SET NULL",
    )
    company = ManyToOne(
        "Company",
        related_name="valuation_layers",
        description="Company",
        default=lambda self: get_user_company(self),
        on_delete="SET NULL",
    )
    currency = ManyToOne(
        "Currency",
        related_name="valuation_layers",
        description="Currency",
        default=lambda self: self.get_default_currency(),
        on_delete="RESTRICT",
    )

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
            # Value-only adjustment layers (e.g. landed costs) carry their lump
            # value in unit_cost with no quantity — total_cost is that value, not
            # quantity × unit_cost.
            if record.move_type == "Adjustment" and (record.quantity or 0) == 0:
                record.total_cost = round(record.unit_cost or 0, 2)
                continue
            # Round to precision=2 to avoid floating-point accumulation errors
            record.total_cost = round((record.quantity or 0) * (record.unit_cost or 0), 2)

    async def update(cls, records, **vals):
        """Prevent modifications after creation — except internal FIFO remaining_qty updates."""
        if _fifo_update_ctx.get():
            return await super().update(records, **vals)
        raise UserError("Valuation layers cannot be modified. Create a new adjustment layer to correct errors.")

    async def delete(cls, records):
        """Prevent deletion."""
        raise UserError("Valuation layers cannot be deleted. They form an immutable cost history.")

    async def _get_costing_method(cls, product):
        """Get costing method from product's category."""
        if not product:
            return "Standard"
        return await product.get_costing_method()

    async def _get_unit_cost(cls, product, fallback_cost=0.0):
        if not product:
            return fallback_cost
        return await product.get_cost() or fallback_cost

    async def _order_layers(cls, layers, location):
        """Order layers based on removal strategy.

        For FEFO, uses prefetched lot data instead of N+1 fetches.
        """
        if not layers:
            return []

        strategy = location.removal_strategy if location else "FIFO"
        if strategy == "LIFO":
            return list(reversed(layers))
        if strategy == "FEFO":
            # Lots should already be prefetched by the caller
            def key(layer):
                lot = layer.lot
                if lot:
                    return lot.removal_date or lot.expiration_date or layer.valuation_date
                return layer.valuation_date

            return sorted(layers, key=key)
        return layers

    async def create_layers_for_move(cls, transfer_move):
        """
        Create cost layers for a transfer move.

        Returns:
            List of created layers.
        """
        created_layers = []

        with elevate():
            await transfer_move.fetch_related(
                "product_variant", "location_from", "location_to", "transfer", "lot", "uom"
            )
            if not transfer_move.product_variant:
                return created_layers

            await transfer_move.product_variant.fetch_related("product")
            product = transfer_move.product_variant.product
            if not product:
                return created_layers  # No product linked to variant
            costing_method = await cls._get_costing_method(product)
            move_uom = transfer_move.uom

            # Derive company from transfer's warehouse, or fall back to location's warehouse
            company = None
            if transfer_move.transfer:
                await transfer_move.transfer.fetch_related("warehouse")
                if transfer_move.transfer.warehouse:
                    await transfer_move.transfer.warehouse.fetch_related("company")
                    company = transfer_move.transfer.warehouse.company

            # Fallback: derive company from source or destination location
            if not company:
                location = transfer_move.location_to or transfer_move.location_from
                if location:
                    await location.fetch_related("warehouse")
                    if location.warehouse:
                        await location.warehouse.fetch_related("company")
                        company = location.warehouse.company

            # Get currency from company
            currency = None
            if company:
                await company.fetch_related("currency")
                currency = company.currency

            move_type = transfer_move.move_type
            qty = transfer_move.quantity or 0

            source_location = transfer_move.location_from
            dest_location = transfer_move.location_to

            # Incoming layers
            if dest_location and move_type in ["Receipt", "Internal", "Adjustment"]:
                unit_cost = transfer_move.unit_cost or await cls._get_unit_cost(product)
                # Round unit_cost to avoid precision issues
                unit_cost = round(unit_cost, 4)

                layer = await cls.create(
                    valuation_date=transfer_move.move_date or datetime.now(),
                    product_variant=transfer_move.product_variant,
                    uom=move_uom,
                    location=dest_location,
                    lot=transfer_move.lot,
                    quantity=qty,
                    remaining_qty=qty,
                    unit_cost=unit_cost,
                    move_type=move_type,
                    transfer_move=transfer_move,
                    transfer=transfer_move.transfer,
                    company=company,
                    currency=currency,
                )
                created_layers.append(layer)

                # The product's maintained average_cost is refreshed once at the
                # end of this method (write-path AVCO), not per layer.

            # Outgoing layers
            if source_location and move_type in ["Delivery", "Internal", "Adjustment", "Scrap"]:
                if costing_method == "FIFO":
                    # When a specific lot is consumed, restrict to layers for that lot.
                    # This ensures FIFO operates within the lot, not across lots.
                    # For non-lot-tracked products, lot is None and all layers are eligible.
                    layer_filter = {
                        "product_variant": transfer_move.product_variant,
                        "location": source_location,
                        "remaining_qty__gt": 0,
                    }
                    if transfer_move.lot:
                        layer_filter["lot"] = transfer_move.lot

                    incoming_layers = (
                        await cls.filter(
                            **layer_filter,
                        )
                        .prefetch_related("lot")
                        .order_by("valuation_date ASC", "id ASC")
                        .all()
                    )

                    incoming_layers = await cls._order_layers(incoming_layers, source_location)
                    remaining = qty

                    for incoming in incoming_layers:
                        if remaining <= 0:
                            break
                        available = incoming.remaining_qty or 0
                        consume = min(available, remaining)
                        if consume <= 0:
                            continue

                        # Ensure remaining_qty never goes negative due to floating-point errors
                        new_remaining = max(0, round(available - consume, 3))
                        token = _fifo_update_ctx.set(True)
                        try:
                            await incoming.update(remaining_qty=new_remaining)
                        finally:
                            _fifo_update_ctx.reset(token)

                        layer = await cls.create(
                            valuation_date=transfer_move.move_date or datetime.now(),
                            product_variant=transfer_move.product_variant,
                            uom=move_uom,
                            location=source_location,
                            lot=transfer_move.lot or incoming.lot,
                            quantity=-consume,
                            remaining_qty=0,
                            unit_cost=round(incoming.unit_cost, 4),
                            move_type=move_type,
                            transfer_move=transfer_move,
                            transfer=transfer_move.transfer,
                            company=company,
                            currency=currency,
                        )
                        created_layers.append(layer)
                        remaining -= consume

                    # If no layers available, fall back to product cost
                    if remaining > 0:
                        fallback_cost = round(await cls._get_unit_cost(product), 4)
                        layer = await cls.create(
                            valuation_date=transfer_move.move_date or datetime.now(),
                            product_variant=transfer_move.product_variant,
                            uom=move_uom,
                            location=source_location,
                            lot=transfer_move.lot,
                            quantity=-remaining,
                            remaining_qty=0,
                            unit_cost=fallback_cost,
                            move_type=move_type,
                            transfer_move=transfer_move,
                            transfer=transfer_move.transfer,
                            company=company,
                            currency=currency,
                        )
                        created_layers.append(layer)
                else:
                    unit_cost = transfer_move.unit_cost or await cls._get_unit_cost(product)
                    unit_cost = round(unit_cost, 4)

                    layer = await cls.create(
                        valuation_date=transfer_move.move_date or datetime.now(),
                        product_variant=transfer_move.product_variant,
                        uom=move_uom,
                        location=source_location,
                        lot=transfer_move.lot,
                        quantity=-qty,
                        remaining_qty=0,
                        unit_cost=unit_cost,
                        move_type=move_type,
                        transfer_move=transfer_move,
                        transfer=transfer_move.transfer,
                        company=company,
                        currency=currency,
                    )
                    created_layers.append(layer)

            # Write-path AVCO: refresh the product's maintained average cost from
            # the now-updated layers, so cost reads stay O(1) instead of summing
            # the whole layer history. (FIFO/Standard read straight from layers /
            # cost_price and need no maintained value.)
            if costing_method == "Average" and created_layers:
                await product.recompute_average_cost()

        return created_layers
