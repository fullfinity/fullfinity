# SPDX-License-Identifier: Apache-2.0
import logging

from fullfinity.engine.base import *

from . import models

_logger = logging.getLogger(__name__)


async def post_install():
    """Give the products that already exist the Buy route new ones get by default.

    `_default_supply_routes` runs at create time and this bridge only exists once
    Purchase is installed, so every product created before that — a catalogue built
    under inventory alone, and all demo data, which loads with the app that owns the
    product rather than with this bridge — has no Supply route and cannot be procured.
    That is an accident of install order, not a decision anyone made, so it is corrected
    here rather than left for the user to discover one product at a time.

    Scoped to products marked purchasable: the create-time default is broader (a new
    product is assumed buyable until told otherwise), but rewriting an existing
    catalogue is a visible act, and "Can be Purchased" is the record's own answer to
    whether buying it makes sense. Products already carrying any Supply route are left
    exactly as they are — see `Product.backfill_supply_route`.
    """
    Product = get_model("Product")

    buy = await Product.resolve_supply_route("Buy")
    if buy:
        products = await Product.filter(purchase_allowed=True).all()
        linked = await Product.backfill_supply_route(buy, products)
        if linked:
            _logger.info("Linked the %s supply route to %s existing product(s).", buy.name, linked)

    await _drive_demo_purchases()


async def _drive_demo_purchases():
    """Take two demo purchase orders further than confirmation, through the same buttons a
    buyer and a storekeeper press: NexGen's second order half received (the rest on a
    backorder), Ironbark's second order received in full, billed, and marked done."""
    from fullfinity.engine.middleware import get_param

    try:
        demo = await get_param("demo")
    except Exception:
        return
    if demo != "true":
        return

    PurchaseOrder = get_model("PurchaseOrder")

    partial = await PurchaseOrder.filter(identifier="demo_po_nexgen_002").first()
    if partial and partial.state == "RFQ":
        await partial.action_confirm()
        await _receive_demo_order(partial, share=0.5)

    complete = await PurchaseOrder.filter(identifier="demo_po_ironbark_002").first()
    if complete and complete.state == "RFQ":
        await complete.action_confirm()
        await _receive_demo_order(complete, share=1.0)
        complete = await PurchaseOrder.filter(id=complete.id).first()
        if complete.bill_status == "To Bill":
            wizard = await get_model("CreateBillWizard").new({"order": complete.id})
            await wizard.action_create_bill()
            await complete.fetch_related("lines")
            bill_lines = (
                await get_model("FinancialDocumentLine")
                .filter(purchase_lines__id__in=[line.id for line in complete.lines or []])
                .prefetch_related("financial_document")
                .all()
            )
            for bill in {bl.financial_document.id: bl.financial_document for bl in bill_lines}.values():
                if bill.state == "Draft":
                    await bill.post()
            complete = await PurchaseOrder.filter(id=complete.id).first()
            # Closed only when it is both billed and received in full — a receipt that could
            # not complete on this install leaves the order open rather than failing it.
            if complete.bill_status == "Fully Billed" and complete.receipt_status == "Fully Received":
                await complete.action_mark_done()

    await _return_demo_purchase("demo_po_ironbark_002")


async def _receive_demo_order(order, share):
    """Count `share` of each line in on the order's first receipt and validate it — a
    shortfall leaves the remainder on a backorder, as the Create Backorder answer does."""
    Transfer = get_model("Transfer")
    receipt_ids = await order._receipt_transfer_ids()
    if not receipt_ids:
        return
    receipt = await Transfer.filter(id=receipt_ids[0]).prefetch_related("lines").first()
    if receipt.state not in ("Ready", "In Progress", "Waiting"):
        return
    for line in receipt.lines or []:
        qty = line.planned_qty if share >= 1 else max(1.0, float(int(line.planned_qty * share)))
        await line.update(done_qty=qty)
    receipt = await Transfer.filter(id=receipt.id).first()
    await receipt.with_ctx(skip_validate_wizard=True, create_backorder=True).action_validate()


async def _return_demo_purchase(identifier):
    """Two of Ironbark's chairs came out of their boxes with split seat shells: they go
    back through Confirm (debit note against the bill, return delivery to the vendor). A
    glass board with a scratched surface is a return still being raised, left as a Draft.

    Built with the order's own draft builder — the one the Return Items wizard uses — so
    each line is capped at what was really received or billed. Skipped when the order
    already has returns (a re-install) or nothing returnable on this install."""
    PurchaseOrder = get_model("PurchaseOrder")
    PurchaseReturn = get_model("PurchaseReturn")
    order = await PurchaseOrder.filter(identifier=identifier).prefetch_related("lines").first()
    if not order or order.state not in ("Purchase Order", "Done"):
        return
    if await PurchaseReturn.filter(purchase_order=order.id).exists():
        return
    by_variant = {}
    for line in order.lines or []:
        if line.display_type == "Product" and line.product_variant_id:
            by_variant.setdefault(line.product_variant_id, line)
    variants = {
        v.identifier: v.id
        for v in await get_model("ProductVariant")
        .filter(identifier__in=["demo_variant_ergo_chair", "demo_variant_glass_board"])
        .all()
    }

    chair_line = by_variant.get(variants.get("demo_variant_ergo_chair"))
    if chair_line and await order._line_returnable_remaining(chair_line) >= 2:
        returned = await order._create_return_draft(line_qty_map={chair_line.id: 2.0})
        await returned.update(reason="Two chairs arrived with split seat shells.")
        returned = await PurchaseReturn.filter(id=returned.id).first()
        await returned.action_confirm()

    board_line = by_variant.get(variants.get("demo_variant_glass_board"))
    if board_line and await order._line_returnable_remaining(board_line) >= 1:
        pending = await order._create_return_draft(line_qty_map={board_line.id: 1.0})
        await pending.update(reason="Scratched writing surface; waiting on the vendor's return authorisation.")
