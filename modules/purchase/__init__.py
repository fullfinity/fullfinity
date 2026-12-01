# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


async def post_install():
    """Confirm selected demo purchase orders to generate PO numbers."""
    from fullfinity.engine.middleware import get_param

    try:
        demo = await get_param("demo")
    except Exception:
        return
    if demo != "true":
        return

    env = env_ctx.get()
    PurchaseOrder = get_model("PurchaseOrder")

    # Confirm the NexGen Tech electronics PO (generates PO sequence number)
    po = await PurchaseOrder.filter(identifier="demo_po_nexgen_001").first()
    if po and po.state == "RFQ":
        await po.action_confirm()
