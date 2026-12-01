# SPDX-License-Identifier: Apache-2.0
import logging
from datetime import datetime, timedelta

from fullfinity.engine.base import *
from . import models

_logger = logging.getLogger(__name__)


async def post_install():
    """Create production locations for warehouses, then seed demo shop-floor activity.

    Manufacturing master data (kit/desk products, BoMs, operations, components) lives in
    demo/demo_mrp_manufacturing.yaml — declared there so the kit BoMs and product variants
    carry stable identifiers the enterprise mrp add-ons reference. The manufacturing *orders*
    can't be declared statically: an order's Components tab and Work Orders are built by the
    confirm/produce lifecycle (picking transfer + work orders), and produced quantities need
    on-hand component stock. So we drive real orders through that lifecycle here instead.
    """
    Warehouse = get_model("Warehouse")

    # Build the full manufacturing chain for every existing warehouse — locations,
    # transfer types AND routes. Backfilling only the Production location (as this
    # once did) left warehouses that predate a preset without the staging locations
    # and without any route to build transfers from.
    for warehouse in await Warehouse.filter().all():
        await warehouse._setup_manufacturing()

    await _backfill_manufacture_route()
    await _seed_demo_manufacturing_orders()


async def _backfill_manufacture_route():
    """Give every product that is built from a bill the Manufacture supply route.

    A product's supply route is set by a create-time default declared by the bridge that
    can honour it, and this app is that bridge for making things — so a product that
    predates its install has none, however complete its bill of materials is. It reads as
    "no supply method assigned" the moment anything asks for it to be supplied, and the
    demo catalogue shipped that way: a finished product with a four-operation routing
    that nothing would ever raise a production order for.

    Having a bill IS the declaration that a product is made, so that is the whole test —
    no separate flag to keep in step with it. Kits and products that already carry a
    Supply route are left alone (see `Product.backfill_supply_route`).
    """
    Product = get_model("Product")
    Bom = get_model("Bom")

    manufacture = await Product.resolve_supply_route("Manufacture")
    if not manufacture:
        return

    product_ids = {bom.product_id for bom in await Bom.filter().all() if bom.product_id}
    if not product_ids:
        return

    products = await Product.filter(id__in=list(product_ids)).all()
    linked = await Product.backfill_supply_route(manufacture, products)
    if linked:
        _logger.info(
            "Linked the %s supply route to %s existing product(s) with a bill of materials.",
            manufacture.name,
            linked,
        )


# On-hand buffer for an UNTRACKED component — flat and generous, since it costs one
# adjustment move however large it is. A tracked component is seeded to what the order
# plan actually consumes plus this headroom instead, because there every unit is a lot
# record (and, for a serial, a move of its own).
_UNTRACKED_COMPONENT_STOCK = 1000.0
_TRACKED_COMPONENT_HEADROOM = 10

# The three manufactured demo products, keyed to their finished variant + BoM.
_DEMO_PRODUCTS = {
    "ws": ("demo_variant_workstation_kit", "demo_bom_workstation_kit"),
    "it": ("demo_variant_it_desk_kit", "demo_bom_it_desk_kit"),
    "desk": ("demo_variant_exec_desk", "demo_bom_exec_desk"),
}

# A spread of orders across every state and all three products. `offset_days` schedules the
# order relative to install day (negative = past, positive = future); Done/In-Progress/
# Cancelled orders sit in the past, Confirmed just ahead, Draft further out — so the app
# opens on a plausible mix of finished, running, planned, and backlogged work.
_DEMO_ORDER_PLAN = [
    # Workstation kits
    {"key": "ws", "qty": 6, "state": "Done", "offset_days": -74, "priority": 0, "origin": "SO-1042"},
    {"key": "ws", "qty": 4, "state": "Done", "offset_days": -51, "priority": 0, "origin": "Stock replenishment"},
    {"key": "ws", "qty": 8, "state": "Done", "offset_days": -30, "priority": 0, "origin": "SO-1120"},
    {"key": "ws", "qty": 5, "state": "In Progress", "offset_days": -2, "priority": 1, "origin": "SO-1205"},
    {"key": "ws", "qty": 6, "state": "Confirmed", "offset_days": 3, "priority": 0, "origin": "SO-1233"},
    {"key": "ws", "qty": 10, "state": "Draft", "offset_days": 9, "priority": 0, "origin": "MPS forecast"},
    # IT desk kits
    {"key": "it", "qty": 4, "state": "Done", "offset_days": -63, "priority": 0, "origin": "SO-1051"},
    {"key": "it", "qty": 3, "state": "Done", "offset_days": -26, "priority": 0, "origin": "SO-1138"},
    {"key": "it", "qty": 5, "state": "Confirmed", "offset_days": 2, "priority": 1, "origin": "SO-1240"},
    {"key": "it", "qty": 6, "state": "Draft", "offset_days": 7, "priority": 0, "origin": "Stock replenishment"},
    {"key": "it", "qty": 4, "state": "Cancelled", "offset_days": -19, "priority": 0, "origin": "SO-1099"},
    # A large fit-out raised last, with the components topped up for everything above but
    # NOT for it: what is left on the shelf covers part of the order, so it waits on the
    # rest as Partially Available — the state a planner chases every day.
    {"key": "it", "qty": 40, "state": "Confirmed", "offset_days": 10, "priority": 0,
     "origin": "SO-1261", "beyond_stock": True},
    # Executive standing desks
    {"key": "desk", "qty": 10, "state": "Done", "offset_days": -68, "priority": 0, "origin": "Stock build"},
    {"key": "desk", "qty": 12, "state": "Done", "offset_days": -38, "priority": 0, "origin": "SO-1130"},
    {"key": "desk", "qty": 8, "state": "In Progress", "offset_days": -3, "priority": 1, "origin": "SO-1210"},
    {"key": "desk", "qty": 15, "state": "Draft", "offset_days": 12, "priority": 0, "origin": "MPS forecast"},
]


async def _seed_demo_manufacturing_orders():
    """Seed component stock and a lifecycle-driven spread of manufacturing orders.

    Demo-gated and guarded by a run-once param. Each order is driven through the real
    confirm/start/produce actions (not a static state write) so its work orders and
    consumed components are genuine; a single order failing is logged and skipped rather
    than aborting the whole demo import.
    """
    from fullfinity.engine.middleware import get_param, set_param

    try:
        if await get_param("demo") != "true":
            return
    except Exception:
        return
    if await get_param("mrp_demo_orders_seeded") == "true":
        return

    ProductVariant = get_model("ProductVariant")
    Bom = get_model("Bom")
    Warehouse = get_model("Warehouse")

    warehouse = (
        await Warehouse.filter(identifier="demo_warehouse_main")
        .prefetch_related("location_stock", "company", "company__currency")
        .first()
    )
    if not warehouse or not warehouse.location_stock:
        # No demo warehouse to build against — nothing to seed. Mark done so we don't retry.
        await set_param("mrp_demo_orders_seeded", "true")
        return

    stock_location = warehouse.location_stock
    currency = warehouse.company.currency if warehouse.company else None

    # 1. Resolve the finished variant + BoM for each product once. The bills are also what
    #    tells us which components exist and how many the plan below will eat.
    resolved = {}
    for key, (variant_ident, bom_ident) in _DEMO_PRODUCTS.items():
        variant = await ProductVariant.filter(identifier=variant_ident).first()
        bom = await Bom.filter(identifier=bom_ident).first()
        if variant and bom:
            resolved[key] = (variant, bom)

    # 2. Top up on-hand stock for every component so production can reserve and consume it
    #    without tripping the reserved-stock floor. Several kit components are shared demo
    #    products (chairs, desks, laptops…) that the sales/purchase/pos demos already stocked
    #    thinly and reserved against — so this ADDS a buffer rather than skipping any
    #    component that happens to already have a level.
    await _seed_component_stock(resolved, stock_location)

    # 3. Drive each planned order through its lifecycle.
    now = utc_now()
    created = 0
    for spec in _DEMO_ORDER_PLAN:
        pair = resolved.get(spec["key"])
        if not pair:
            continue
        variant, bom = pair
        start_dt = now + timedelta(days=spec["offset_days"])
        try:
            await _drive_demo_mo(
                variant=variant,
                bom=bom,
                qty=float(spec["qty"]),
                state=spec["state"],
                warehouse=warehouse,
                currency=currency,
                start_dt=start_dt,
                priority=spec["priority"],
                origin=spec["origin"],
            )
            created += 1
        except Exception as exc:  # noqa: BLE001 — one bad order must not abort demo import
            _logger.warning(
                "Skipped demo manufacturing order (%s x%s → %s): %s",
                spec["key"], spec["qty"], spec["state"], exc,
            )

    _logger.info("Seeded %s/%s demo manufacturing orders", created, len(_DEMO_ORDER_PLAN))
    await set_param("mrp_demo_orders_seeded", "true")


async def _component_demand(resolved):
    """Units of each component the order plan will consume, keyed by variant id.

    Read off the bills rather than a hand-kept component list: the list was a second
    source of truth for something the BoMs already state, and it drifted — it named a
    serial-tracked laptop that the blanket top-up below then stocked without serials.
    """
    planned = {}
    for spec in _DEMO_ORDER_PLAN:
        if spec.get("beyond_stock"):
            continue
        planned[spec["key"]] = planned.get(spec["key"], 0.0) + float(spec["qty"])

    demand = {}
    for key, (_variant, bom) in resolved.items():
        await bom.fetch_related("lines")
        per_bom = bom.quantity or 1.0
        for line in bom.lines or []:
            if not line.component_variant_id:
                continue
            units = line.quantity * planned.get(key, 0.0) / per_bom
            demand[line.component_variant_id] = demand.get(line.component_variant_id, 0.0) + units
    return demand


async def _seed_component_stock(resolved, stock_location):
    """Stock every BoM component, honouring how each one is tracked.

    A TRACKED component has to arrive on real lots/serials. A flat lot-less top-up counts
    towards On Hand but can never be reserved, picked or consumed — reservation skips
    lot-less levels for a tracked product — so it is pure phantom: the serial-tracked
    laptop in the IT desk kit read as 1072 units on hand against 72 real ones, every
    serial-tracking screen disagreeing with the product's own quantity.

    Everything goes through the audited move path for the same reason the inventory demo
    does: seeded stock should carry a ledger entry and a cost layer like any other receipt,
    not appear as a quantity nothing accounts for.
    """
    ProductVariant = get_model("ProductVariant")
    Lot = get_model("Lot")
    TransferMove = get_model("TransferMove")

    for variant_id, units in (await _component_demand(resolved)).items():
        variant = await ProductVariant.filter(id=variant_id).first()
        if not variant:
            continue
        await variant.fetch_related("product")
        product = variant.product
        tracking = product.tracking if product else "None"

        if tracking == "None":
            await TransferMove.record(
                product_variant=variant,
                quantity=_UNTRACKED_COMPONENT_STOCK,
                dest_location=stock_location,
                move_type="Adjustment",
                origin="DEMO-MRP-COMPONENTS",
            )
            continue

        needed = int(units) + _TRACKED_COMPONENT_HEADROOM
        # Prefixed so these never collide with the lots the inventory demo seeds for the
        # same products (SN-LPT-…, TON-…) — two demos stocking one tracked product is
        # exactly the situation that has to stay unambiguous.
        code = (product.default_code or f"V{variant_id}").replace(" ", "")

        if tracking == "Serial":
            for i in range(1, needed + 1):
                serial = await Lot.create(
                    name=f"SN-MRP-{code}-{i:04d}", product=product, lot_type="Serial"
                )
                await TransferMove.record(
                    product_variant=variant,
                    quantity=1,
                    dest_location=stock_location,
                    move_type="Adjustment",
                    origin="DEMO-MRP-COMPONENTS",
                    lot=serial,
                )
        else:
            lot = await Lot.create(name=f"LOT-MRP-{code}", product=product, lot_type="Lot")
            await TransferMove.record(
                product_variant=variant,
                quantity=float(needed),
                dest_location=stock_location,
                move_type="Adjustment",
                origin="DEMO-MRP-COMPONENTS",
                lot=lot,
            )


async def _drive_demo_mo(
    *, variant, bom, qty, state, warehouse, currency, start_dt, priority, origin
):
    """Create one MO and advance it to `state` via the real actions, back-dating dates."""
    MO = get_model("ManufacturingOrder")
    ProduceWizard = get_model("ProduceWizard")

    # The production UoM normally defaults from the product via the form's
    # on_product_variant ui-effect; a programmatic create doesn't run effects, so
    # resolve it explicitly here (otherwise every demo MO shows a bare quantity with
    # no unit suffix).
    await variant.fetch_related("product")
    product = variant.product
    uom = None
    if product:
        await product.fetch_related("uom")
        uom = product.uom

    vals = dict(
        product_variant=variant,
        bom=bom,
        quantity=qty,
        warehouse=warehouse,
        scheduled_start=start_dt,
        priority=priority,
        origin=origin,
    )
    if uom:
        vals["uom"] = uom
    if currency:
        vals["currency"] = currency

    mo = await MO.create(**vals)
    mo = await MO.filter(id=mo.id).first()

    if state == "Draft":
        # A Draft MO skips action_confirm (which expands the BoM), and its component
        # lines are otherwise filled by the form's on_bom_change effect — which a
        # programmatic create doesn't run. Expand them here so the Components tab isn't
        # empty for the seeded draft orders.
        await mo.fetch_related("bom")
        await mo.bom.fetch_related("lines")
        await mo._expand_bom_lines()
        # Its routing too, as the form plans it on choosing the bill: draft work orders the
        # planner reviews before confirming, which confirm then promotes.
        for work_order in await mo._plan_work_orders(await mo._mo_qty_in_bom_uom()):
            work_order.manufacturing_order = mo
            await work_order.save()
        return

    if state == "Cancelled":
        await mo.action_cancel()
        return

    # Confirmed and beyond: build work orders + component picking transfer.
    await mo.action_confirm()
    mo = await MO.filter(id=mo.id).first()
    if state == "Confirmed":
        return

    # In Progress: start production (auto-starts the first work order).
    await mo.action_start()
    mo = await MO.filter(id=mo.id).first()
    if state == "In Progress":
        # action_start stamps actual_start = now(); anchor it to the scheduled start instead.
        await mo.update(actual_start=start_dt)
        return

    # Done: produce the full quantity, then back-date the actuals so throughput and
    # lead-time reporting reads as historical rather than piled onto install day.
    wizard = await ProduceWizard.new({"manufacturing_order": mo.id, "quantity": qty})
    await wizard.action_produce()
    mo = await MO.filter(id=mo.id).first()
    # A short, quantity-scaled production window ending in the (back-dated) past.
    end_dt = start_dt + timedelta(hours=min(8.0, 1.5 + 0.4 * qty))
    await mo.update(actual_start=start_dt, actual_end=end_dt)
