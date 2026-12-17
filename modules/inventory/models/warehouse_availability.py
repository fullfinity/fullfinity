# SPDX-License-Identifier: Apache-2.0
"""Whether a warehouse can supply a line: the one answer behind every stock indicator.

A quote's lines and a draft manufacturing order's components both ask "can this
warehouse supply this many of this, and if not, when?". They used to answer it twice —
the quote across the warehouse's storage locations, the order at its source location
only — so one component could read differently on the two screens at the same moment.
Both read `Warehouse.stock_availability` now, and the indicator they draw (the
`SummaryIndicator` widget) is fed one payload shape.
"""
from datetime import datetime

from fullfinity.engine.base import *
from fullfinity.engine.utils import is_zero

# Status → indicator colour (Mantine palette), beside the status that picks it.
STOCK_STATUS_COLORS = {"In Stock": "green", "Partial": "orange", "Out of Stock": "red"}

# Transfers whose goods have not arrived yet.
_PENDING_TRANSFER_STATES = ["Draft", "Waiting", "Ready", "In Progress"]


class WarehouseAvailability(Model):
    __inherit__ = "Warehouse"

    async def stock_availability(cls, needs):
        """For each ``(variant, quantity, uom, warehouse)`` in ``needs``: ``None`` when the
        line has nothing to check (no variant or warehouse, a product that is not stocked),
        else ``(status, summary)``.

        ``status`` is "In Stock", "Partial" or "Out of Stock": free stock at the warehouse
        (on hand in its storage locations, less what other documents hold) against the
        quantity. ``summary`` is the indicator's payload — ``{status, color, uom, rows}`` —
        with Available / On hand / Reserved, Incoming when supply is open, Expected (the
        earliest supply date) when the line cannot be met from stock, and the warehouse when
        there is more than one to choose from. Figures are in the line's unit, so they read
        against the quantity beside them.

        Answered positionally, because the lines of an unsaved document have no ids. Batched:
        a few grouped queries per warehouse for the whole page, never per line. Elevated: the
        reader (a salesperson, a planner) needs no access to reservations or transfer plans
        to be told whether stock is there, and every read is scoped to the warehouse named, so
        elevation lifts the model gate and never the company boundary.
        """
        results = [None] * len(needs)
        work = []
        for position, (variant, quantity, uom, warehouse) in enumerate(needs):
            if not variant or not warehouse:
                continue
            await variant.fetch_related("product", "product__uom")
            product = variant.product
            if not product or not (product.track_inventory or product.is_kit):
                continue
            work.append((position, variant, quantity, uom, warehouse))
        if not work:
            return results

        with elevate():
            by_warehouse = {}
            for _position, variant, _quantity, _uom, warehouse in work:
                by_warehouse.setdefault(warehouse.id, (warehouse, {}))[1][variant.id] = variant

            stock, incoming, supply_dates = {}, {}, {}
            for warehouse, variants in by_warehouse.values():
                ids = list(variants)
                for vid, figures in (await cls._availability_stock(list(variants.values()), warehouse)).items():
                    stock[(vid, warehouse.id)] = figures
                for vid, qty in (await cls._availability_incoming(ids, warehouse)).items():
                    incoming[(vid, warehouse.id)] = qty
                for vid, when in (await cls._availability_supply_dates(ids, warehouse)).items():
                    supply_dates[(vid, warehouse.id)] = when

            # Naming the warehouse tells the reader something only when there is more than
            # one — the same setting the documents' own Warehouse field is gated on.
            multi_warehouse = bool(
                await get_model("Configuration").get_config("inventory_use_multi_warehouses")
            )

        for position, variant, quantity, uom, warehouse in work:
            key = (variant.id, warehouse.id)
            on_hand_base, reserved_base = stock.get(key, (0.0, 0.0))
            available_base = on_hand_base - reserved_base
            incoming_base = incoming.get(key, 0.0)

            # Compared in the stocking unit; reported in the line's.
            unit = uom or variant.product.uom
            need_base = await variant.to_stock_uom(quantity, unit)
            if available_base <= 0:
                status = "Out of Stock"
            elif is_zero(need_base - available_base, digits=6) or available_base > need_base:
                status = "In Stock"
            else:
                status = "Partial"

            async def shown(qty_base):
                qty = await variant.from_stock_uom(qty_base, unit)
                return unit.round_qty(qty) if unit else qty

            rows = [
                {"label": "Available", "value": await shown(available_base)},
                {"label": "On hand", "value": await shown(on_hand_base)},
                {"label": "Reserved", "value": await shown(reserved_base)},
            ]
            if incoming_base > 0:
                rows.append({"label": "Incoming", "value": await shown(incoming_base)})
            # When supply is due matters only for what stock cannot cover now.
            expected = supply_dates.get(key) if status != "In Stock" else None
            if expected:
                rows.append({"label": "Expected", "value": expected.isoformat(), "type": "date"})
            if multi_warehouse:
                rows.append({"label": "Warehouse", "value": warehouse.name})
            results[position] = (
                status,
                {
                    "status": status,
                    "color": STOCK_STATUS_COLORS[status],
                    "uom": unit.name if unit else None,
                    "rows": rows,
                },
            )
        return results

    async def _availability_stock(cls, variants, warehouse):
        """``{variant_id: (on_hand, reserved)}`` at ``warehouse``, in each product's stocking
        unit: on hand across its storage locations, and the unconsumed part of the
        reservations held on that stock.

        Two grouped queries for the whole set. A kit holds no stock of its own; its figure is
        the variant's virtual availability (from its components), reported as on hand with
        nothing reserved — not yet warehouse-scoped, still the useful signal.
        """
        result = {}
        stocked = []
        for variant in variants:
            if variant.product and variant.product.is_kit:
                await RecordList([variant]).hydrate_calculated_fields(only_fields={"qty_available"})
                result[variant.id] = (variant.qty_available, 0.0)
            else:
                stocked.append(variant.id)
                result[variant.id] = (0.0, 0.0)
        if not stocked:
            return result

        on_hand_rows = await (
            get_model("StockLevel")
            .filter(
                product_variant__in=stocked,
                location__warehouse=warehouse,
                location__location_type="Storage",
            )
            .order_by()
            .annotate(on_hand=Sum("quantity"))
            .group_by("product_variant__id")
            .all()
        )
        held_rows = await (
            get_model("StockReservation")
            .filter(
                product_variant__in=stocked,
                state__in=["Reserved", "Partially Consumed"],
                stock_level__location__warehouse=warehouse,
                stock_level__location__location_type="Storage",
            )
            .order_by()
            .annotate(reserved=Sum("quantity"), consumed=Sum("quantity_consumed"))
            .group_by("product_variant__id")
            .all()
        )
        held = {
            row["product_variant__id"]: max(0.0, (row.get("reserved") or 0.0) - (row.get("consumed") or 0.0))
            for row in held_rows
        }
        for row in on_hand_rows:
            vid = row["product_variant__id"]
            result[vid] = (row.get("on_hand") or 0.0, held.pop(vid, 0.0))
        for vid, reserved in held.items():
            result[vid] = (0.0, reserved)
        return result

    async def _availability_incoming(cls, variant_ids, warehouse):
        """``{variant_id: qty}`` still to arrive into ``warehouse`` by receipt or internal
        transfer (planned less already received), in the stocking unit. Variants with
        nothing open are absent.

        Stored columns only, the variant read as an FK id: hydrating the plans' own computed
        fields would derive a shortfall and exploded quantity for every pending plan in the
        warehouse just to add up a number.
        """
        scope = dict(
            product_variant__in=list(variant_ids),
            transfer__state__in=_PENDING_TRANSFER_STATES,
            transfer__transfer_type__move_type__in=["Receipt", "Internal"],
            transfer__dest_location__warehouse=warehouse,
        )
        result = {}
        plans = await (
            get_model("TransferPlan").filter(**scope)
            .skip_calculated_fields().with_fields("product_variant", "quantity").all()
        )
        for plan in plans:
            if plan.product_variant_id:
                result[plan.product_variant_id] = result.get(plan.product_variant_id, 0.0) + plan.quantity
        lines = await (
            get_model("TransferLine").filter(**scope)
            .skip_calculated_fields().with_fields("product_variant", "done_qty").all()
        )
        for line in lines:
            if line.product_variant_id:
                result[line.product_variant_id] = result.get(line.product_variant_id, 0.0) - line.done_qty
        return {vid: qty for vid, qty in result.items() if qty > 1e-9}

    async def _availability_supply_dates(cls, variant_ids, warehouse):
        """``{variant_id: date}``: the earliest date open supply reaches ``warehouse`` —
        here, a receipt or internal transfer's scheduled date. Supply of another kind
        extends this and calls ``super()``: manufacturing adds its open orders.
        """
        plans = await (
            get_model("TransferPlan")
            .filter(
                product_variant__in=list(variant_ids),
                transfer__state__in=_PENDING_TRANSFER_STATES,
                transfer__transfer_type__move_type__in=["Receipt", "Internal"],
                transfer__dest_location__warehouse=warehouse,
            )
            .prefetch_related("transfer")
            .skip_calculated_fields()
            .all()
        )
        result = {}
        for plan in plans:
            when = plan.transfer.scheduled_date if plan.transfer else None
            if not when or not plan.product_variant_id:
                continue
            when = when.date() if isinstance(when, datetime) else when
            vid = plan.product_variant_id
            if vid not in result or when < result[vid]:
                result[vid] = when
        return result
