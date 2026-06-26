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
