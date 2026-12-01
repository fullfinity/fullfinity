# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


async def post_install():
    """On a demo database, bill the job the demo shows as finished, through Create Invoice —
    so the orders list holds one at the end of its life, not only jobs still in the field."""
    from fullfinity.engine.middleware import get_param

    try:
        demo = await get_param("demo")
    except Exception:
        return
    if demo != "true":
        return

    FieldServiceOrder = get_model("FieldServiceOrder")
    order = await FieldServiceOrder.filter(identifier="demo_fs_order_oasis_done").first()
    if order and order.state == "Done" and not order.invoices_count:
        await order.action_create_invoice()
        await _post_draft_invoices(order)


async def _post_draft_invoices(order):
    """Post the draft invoices raised from `order`'s lines — the billing clerk's Confirm.
    A line only counts as invoiced once its invoice is posted."""
    await order.fetch_related("lines", "lines__invoice_lines", "lines__invoice_lines__financial_document")
    drafts = {
        il.financial_document.id: il.financial_document
        for line in order.lines or []
        for il in line.invoice_lines or []
        if il.financial_document and il.financial_document.state == "Draft"
    }
    for document in drafts.values():
        await document.post()
