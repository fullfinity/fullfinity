# SPDX-License-Identifier: Apache-2.0
"""Rental-inventory data migrations — hooks referenced by `data` ledger entries
(schema_changes.yaml). Each runs once per database via the id clock and is a no-op where it
does not apply."""
import logging

from fullfinity.engine.base import elevate
from fullfinity.engine.context import get_model

logger = logging.getLogger(__name__)


async def bring_rented_stock_back_onto_the_books(env):
    """Put every unit currently out on rent back on the company's books, at On Rent.

    A pickup used to ship the goods to the Customer location as a delivery: the cost engine
    issued them out of stock and, under automated valuation, booked their cost as cost of
    sales — as if they had been sold. A rental is an operating lease; the company keeps the
    asset while the customer has it. Pickup now relocates the goods to the warehouse's own
    On Rent location and books nothing.

    Orders still out when this runs were picked up the old way, so their units sit at the
    Customer location and their cost is in the P&L. Each is brought back to On Rent as the
    return of that delivery — valued at what the pickup issued, so the cost of sales it
    booked is reversed exactly — and the order's eventual return then relocates it from On
    Rent like any other. Orders already returned the old way are history: their goods came
    back and nothing is left out.

    Idempotent: what has already come back from the Customer location under the order's
    name (an old return, or this migration's own move) is netted off, so a replay finds
    nothing outstanding.
    """
    if env.model_registry.get("RentalOrder") is None:
        return
    RentalOrder = get_model("RentalOrder")
    TransferMove = get_model("TransferMove")
    CostLayer = get_model("CostLayer")

    moved = 0
    with elevate():
        for order in await RentalOrder.filter(state="Picked Up").all():
            out = await TransferMove.filter(
                origin=order.name, location_to__location_type="Customer"
            ).prefetch_related("product_variant", "location_to").all()
            if not out:
                continue
            back = await TransferMove.filter(
                origin__in=[order.name, f"Return {order.name}"],
                location_from__location_type="Customer",
            ).all()
            await order.fetch_related("warehouse")
            if not order.warehouse:
                continue
            on_rent = await order.warehouse.rental_location()

            by_variant = {}
            for move in out:
                entry = by_variant.setdefault(move.product_variant_id, [move.product_variant, move.location_to, 0.0, []])
                entry[2] += move.quantity
                entry[3].append(move.id)
            for move in back:
                if move.product_variant_id in by_variant:
                    by_variant[move.product_variant_id][2] -= move.quantity

            for variant, customer_location, outstanding, move_ids in by_variant.values():
                if outstanding <= 1e-9:
                    continue
                rows = await CostLayer.filter(transfer_move__in=move_ids).values_list(
                    "quantity", "total_cost"
                ).all()
                await TransferMove.record(
                    product_variant=variant,
                    quantity=outstanding,
                    source_location=customer_location,
                    dest_location=on_rent,
                    move_type="Internal",
                    origin=order.name,
                    unit_cost=CostLayer.issued_unit_cost(rows),
                )
                moved += 1
    if moved:
        logger.info("Brought %d rented stock line(s) back onto the books at On Rent", moved)
