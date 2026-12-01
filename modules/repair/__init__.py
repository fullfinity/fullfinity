# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


async def post_install():
    """On a demo database, finish one repair, bill it and post the invoice, through the buttons a technician
    and a billing clerk press — so the list holds a repair at the end of its life too."""
    from fullfinity.engine.middleware import get_param

    try:
        demo = await get_param("demo")
    except Exception:
        return
    if demo != "true":
        return

    RepairOrder = get_model("RepairOrder")
    repair = await RepairOrder.filter(identifier="demo_repair_tanaka_laptop").first()
    if not repair or repair.state != "Under Repair":
        return
    await repair.action_end_repair()
    repair = await RepairOrder.filter(id=repair.id).first()
    await repair.action_create_invoice()
    await _post_draft_invoices(repair)
    repair = await RepairOrder.filter(id=repair.id).first()
    await repair.action_done()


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
