# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *

# Each vendor's quoted unit price per product, as they would enter it on their RFQ.
_DEMO_QUOTES = {
    "demo_tender_safety_vendor_ironbark": {"demo_variant_first_aid_kit": 33.50, "demo_variant_safety_glasses": 5.40},
    "demo_tender_safety_vendor_titan": {"demo_variant_first_aid_kit": 36.00, "demo_variant_safety_glasses": 5.90},
}
_DEMO_WINNER = "demo_tender_safety_vendor_ironbark"


async def post_install():
    """On a demo database, run the safety-stock tender to its award through the steps a
    buyer takes: Send (one RFQ per vendor), each vendor's prices entered on its RFQ, every
    line awarded to the cheaper vendor, then Award — which confirms the winning RFQ into a
    purchase order and cancels the other."""
    from fullfinity.engine.middleware import get_param

    try:
        demo = await get_param("demo")
    except Exception:
        return
    if demo != "true":
        return

    Tender = get_model("Tender")
    tender = await Tender.filter(identifier="demo_tender_safety_stock").first()
    if not tender or tender.state != "Draft":
        return
    await tender.action_send()

    TenderVendor = get_model("TenderVendor")
    ProductVariant = get_model("ProductVariant")
    for vendor_identifier, prices in _DEMO_QUOTES.items():
        invited = (
            await TenderVendor.filter(identifier=vendor_identifier).prefetch_related("rfq", "rfq__lines").first()
        )
        if not invited or not invited.rfq:
            return
        for variant_identifier, price in prices.items():
            variant = await ProductVariant.filter(identifier=variant_identifier).first()
            for line in invited.rfq.lines or []:
                if line.display_type == "Product" and variant and line.product_variant_id == variant.id:
                    await line.update(unit_price=price)

    winner = await TenderVendor.filter(identifier=_DEMO_WINNER).first()
    tender = await Tender.filter(id=tender.id).prefetch_related("lines").first()
    for line in tender.lines or []:
        await line.update(awarded_vendor=winner.id)
    await tender.action_award()
