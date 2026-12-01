# SPDX-License-Identifier: Apache-2.0
from . import models

from fullfinity.engine.base import *


async def post_install():
    """Confirm demo sale orders to generate delivery orders."""
    from fullfinity.engine.middleware import get_param

    try:
        demo = await get_param("demo")
    except Exception:
        return
    if demo != "true":
        return

    SaleOrder = get_model("SaleOrder")

    demo_order_identifiers = [
        "demo_order_summit_delivery_001",
        "demo_order_clearview_delivery_001",
        "demo_order_greenleaf_delivery_001",
        "demo_order_nordic_delivery_001",
        "demo_order_copperton_delivery_001",
    ]
    for identifier in demo_order_identifiers:
        order = await SaleOrder.filter(identifier=identifier).first()
        if order and order.state == "Quote":
            await order.action_confirm()

    await _close_demo_order("demo_order_tanaka_001")
    await _return_demo_order("demo_order_tanaka_001")


async def _close_demo_order(identifier):
    """Ship a billed demo order and close it: its delivery picked in full and validated,
    then Mark as Done if validating did not already close it (a fully delivered, fully
    invoiced order closes itself)."""
    SaleOrder = get_model("SaleOrder")
    Transfer = get_model("Transfer")
    order = await SaleOrder.filter(identifier=identifier).first()
    if not order or order.state != "Confirmed" or order.invoice_status != "Fully Invoiced":
        return
    for transfer_id in await order._delivery_transfer_ids():
        delivery = await Transfer.filter(id=transfer_id).first()
        if delivery.state == "Waiting":
            # Confirmed before the demo's opening stock existed: Check Availability now.
            await delivery.action_reserve_stock()
        delivery = await Transfer.filter(id=transfer_id).prefetch_related("lines").first()
        if delivery.state not in ("Ready", "In Progress"):
            continue
        for line in delivery.lines or []:
            if line.done_qty < line.planned_qty:
                await line.update(done_qty=line.planned_qty)
        delivery = await Transfer.filter(id=delivery.id).first()
        await delivery.with_ctx(skip_validate_wizard=True).action_validate()
    # Closed only when the order says it is delivered — the same answer Mark as Done checks.
    # On an install where the goods could not ship (the demo stock did not load), the order
    # stays open; Mark as Done would rightly refuse it, and that refusal aborted the install.
    order = await SaleOrder.filter(id=order.id).first()
    if order.state == "Confirmed" and order.delivery_status in ("Fully Delivered", "Nothing to Deliver"):
        await order.action_mark_done()


async def _return_demo_order(identifier):
    """Tanaka sent goods back after delivery: two monitors arrived with cracked panels
    and are returned through Confirm (credit note posted, return receipt raised); one desk
    is a return still being agreed, left as a Draft.

    Built with the same draft builder the Return Items wizard and the delivery's Return
    action use, so each line is capped at what is really returnable. Skipped when the order
    already has returns (a re-install) or has nothing returnable yet (it never shipped or
    billed on this install)."""
    SaleOrder = get_model("SaleOrder")
    SaleReturn = get_model("SaleReturn")
    order = await SaleOrder.filter(identifier=identifier).prefetch_related("lines").first()
    if not order or order.state not in ("Confirmed", "Done"):
        return
    if await SaleReturn.filter(sale_order=order.id).exists():
        return
    by_variant = {}
    for line in order.lines or []:
        if line.display_type == "Product" and line.product_variant_id:
            by_variant.setdefault(line.product_variant_id, line)
    variants = {
        v.identifier: v.id
        for v in await get_model("ProductVariant")
        .filter(identifier__in=["demo_variant_widescreen", "demo_variant_standing_desk"])
        .all()
    }

    monitor_line = by_variant.get(variants.get("demo_variant_widescreen"))
    if monitor_line and await order._line_returnable_remaining(monitor_line) >= 2:
        returned = await order._create_return_draft(line_qty_map={monitor_line.id: 2.0})
        await returned.update(reason="Two monitors arrived with cracked panels.")
        returned = await SaleReturn.filter(id=returned.id).first()
        await returned.action_confirm()

    desk_line = by_variant.get(variants.get("demo_variant_standing_desk"))
    if desk_line and await order._line_returnable_remaining(desk_line) >= 1:
        pending = await order._create_return_draft(line_qty_map={desk_line.id: 1.0})
        await pending.update(reason="Customer reports a wobbling frame; awaiting photos before accepting the return.")
