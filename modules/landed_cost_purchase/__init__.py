# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from . import models


async def post_install():
    """On a demo database, leave one landed cost applied to a purchase order, in Draft:
    the freight on Ironbark's second order, which the purchase demo receives in full.
    It is the only kind of landed cost this bridge makes, and neither app's own demo
    makes one."""
    from fullfinity.engine.middleware import get_param

    try:
        demo = await get_param("demo")
    except Exception:
        return
    if demo != "true":
        return

    order = await get_model("PurchaseOrder").filter(identifier="demo_po_ironbark_002").first()
    freight = await get_model("Product").filter(default_code="LC-FREIGHT").first()
    if not order or not freight or order.receipt_status != "Fully Received":
        return
    LandedCost = get_model("LandedCost")
    if await LandedCost.filter(purchase_orders__id=order.id).exists():
        return
    with elevate():
        landed_cost = await LandedCost.create(
            company=order.company_id,
            applies_to="Purchase Orders",
            purchase_orders=[["link", [order.id]]],
        )
        await get_model("LandedCostLine").create(
            landed_cost=landed_cost.id,
            product=freight.id,
            description="Inbound freight",
            amount=85.0,
            split_method="By Value",
        )
