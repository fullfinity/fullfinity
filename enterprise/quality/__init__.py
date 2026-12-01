# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Quality install hooks."""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx


# The demo control points ship with no control location because the locations they would
# name do not exist until a warehouse is created — warehouse locations and transfer types
# are built programmatically and carry no seed identifier, so demo YAML cannot reference
# them. Left as-is the demo is inert: every point resolves nowhere and not one check is
# ever generated, which is exactly the silent no-op this module was full of.
#
# So bind them here, to Stock scoped to Receipts. That needs no route change and works on
# the Direct (single-step) warehouses the demo ships: checks are generated when a receipt
# lands in Stock, and the gate fires when those goods are released from it.
_DEMO_POINTS = (
    "demo_quality_point_laptop_poweron",
    "demo_quality_point_monitor_pixels",
    "demo_quality_point_cable_resistance",
    "demo_quality_point_desk_travel",
    "demo_quality_point_chair_adjust",
    "demo_quality_point_safety_visual",
    "demo_quality_point_toner_sample",
    "demo_quality_point_incoming_visual",
)


async def post_install():
    """Point the demo control points at a location goods actually pass through."""
    env = env_ctx.get()
    QualityControlPoint = get_model("QualityControlPoint")

    points = await QualityControlPoint.filter(identifier__in=list(_DEMO_POINTS)).all()
    if not points:
        return  # no demo data in this database

    # The demo's own main warehouse, by the identifier the inventory demo ships it under —
    # the demo points pair with the demo stock. Without it, the installing company's main
    # warehouse (`Warehouse.main_for_company`, the one answer to "which warehouse by
    # default"). Never "the oldest warehouse in the database": on a multi-company install
    # that is any company's, and the points would inspect stock nobody here receives.
    Warehouse = get_model("Warehouse")
    warehouse = await Warehouse.filter(identifier="demo_warehouse_main").first()
    if not warehouse:
        warehouse = await Warehouse.main_for_company(env.company_id)
    if not warehouse:
        return
    await warehouse.fetch_related("location_quality", "location_stock")

    # A dedicated Quality Control location when the warehouse has one (multi-step
    # reception); otherwise Stock, which every warehouse has.
    location = warehouse.location_quality or warehouse.location_stock
    if not location:
        return

    TransferType = get_model("TransferType")
    receipts = await TransferType.filter(
        warehouse=warehouse.id, move_type="Receipt"
    ).all()
    receipt_ids = [t.id for t in receipts]

    for point in points:
        if point.control_location_id:
            continue  # an explicitly bound demo point stays where it was authored
        vals = {"control_location": location.id}
        # Scoped to receipts so a control point on Stock inspects goods arriving from a
        # vendor rather than every internal move that happens to land there.
        if receipt_ids:
            vals["transfer_types"] = [["set", receipt_ids]]
        await point.update(**vals)
