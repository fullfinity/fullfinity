# SPDX-License-Identifier: Apache-2.0
"""Deferred-COGS recognition engine.

Not a model (``_`` prefix keeps it out of model discovery) — pure helpers driven by the
FinancialDocument (invoice) and CostLayer (delivery) hooks in this module.

Under perpetual inventory, a sale-linked delivery parks its cost in the Deferred COGS
interim account (Dr Deferred COGS / Cr Stock Valuation) instead of expensing it at
shipment — inventory has left, but the cost isn't yet matched to revenue. The customer
invoice then recognizes it (Dr COGS / Cr Deferred COGS), so gross margin lands in the
period the sale is billed.

Recognition is a property of the sale line's delivered-vs-invoiced position, tracked on
the line (``deferred_cogs_recognized_qty`` / ``_amount``). Every trigger recomputes the
target from the authoritative signed nets — ``qty_delivered`` (deliveries add, received
returns subtract) capped against ``qty_invoiced`` (invoices add, credit notes subtract) —
and posts only the signed delta at the current delivered unit cost. This makes it:

- **idempotent** — re-running against an unchanged position posts nothing;
- **order-independent** — deliver-then-invoice and invoice-then-deliver converge, because
  both the delivery-validate and invoice-post hooks call the same recompute;
- **self-reversing** — a credit note or a cancel lowers ``qty_invoiced``, so the target
  drops and the delta is a reversing entry, with no separate reversal path.

Inert unless the line's company has ``perpetual_inventory`` enabled.
"""

from fullfinity.engine.base import as_company, company_today, elevate, get_model
from fullfinity.engine.currency_convert import amount_in
from fullfinity.engine.utils import money_is_zero, round_money


async def recognize_for_invoice(doc):
    """Recognize/adjust Deferred COGS for every sale line a posted customer invoice or
    credit note touches (called after post AND after cancel — the recompute handles both)."""
    if doc.type not in ("Customer Invoice", "Credit Note"):
        return
    await doc.fetch_related("company")
    if not doc.company or not await _perpetual(doc.company.id):
        return

    await doc.fetch_related("lines")
    seen = set()
    for line in doc.lines or []:
        await line.fetch_related("sale_lines")
        for sl in line.sale_lines or []:
            if sl.id not in seen:
                seen.add(sl.id)
                await recognize_sale_line(sl.id, entry_date=doc.date)


async def recognize_for_transfer(transfer):
    """Recognize Deferred COGS for the sale lines a validated delivery fulfills — the
    invoice-before-delivery path (the invoice-post hook found no delivered cost then)."""
    await transfer.fetch_related("lines", "lines__sale_line")
    seen = set()
    for tl in transfer.lines or []:
        sl = tl.sale_line
        if sl and sl.id not in seen:
            seen.add(sl.id)
            await recognize_sale_line(sl.id)


async def recognize_sale_line(sale_line_id, entry_date=None):
    """Recompute a sale line's target recognized COGS and post the signed delta.

    Target = delivered unit cost × min(net delivered qty, net invoiced qty). The delta
    against what's already recognized is posted Dr COGS / Cr Deferred COGS (recognition)
    or the reverse (unwind on credit/cancel/return), and the line's recognized figures
    are advanced to the new target.
    """
    SaleOrderLine = get_model("SaleOrderLine")
    sale_line = await SaleOrderLine.filter(id=sale_line_id).first()
    if not sale_line:
        return

    await sale_line.fetch_related(
        "company", "order", "uom", "product_variant", "product_variant__product",
    )
    company = sale_line.company
    if not company or not await _perpetual(company.id):
        return
    variant = sale_line.product_variant
    product = variant.product if variant else None
    if not product or not product.track_inventory:
        return  # only stockable goods carry a COGS
    # Read as the line's company: the category's accounts are each company's own.
    category = await get_model("CostLayer").posting_category(product.category_id, company.id)
    if not category:
        return

    rounding = await _rounding(company)

    delivered_qty = sale_line.qty_delivered        # signed net (returns subtract)
    invoiced_qty = sale_line.qty_invoiced          # signed net (credits subtract)
    target_qty = max(0.0, min(delivered_qty, invoiced_qty))

    # The delivered cost is per STOCK unit (layers are kept in the product's own unit); the
    # line's quantities are in the unit it was sold in. Multiplying the two directly valued
    # a dozen sold at the cost of one unit.
    delivered_unit_cost = await sale_line.delivered_unit_cost()
    unit_cost = delivered_unit_cost or 0.0
    target_stock_qty = await variant.to_stock_uom(target_qty, sale_line.uom)
    currency = company.currency  # fetched by _rounding; amounts are stated in its step
    target_amount = round_money(unit_cost * target_stock_qty, currency)

    prior_qty = sale_line.deferred_cogs_recognized_qty
    prior_amount = sale_line.deferred_cogs_recognized_amount
    delta_amount = round_money(target_amount - prior_amount, currency)

    if not money_is_zero(delta_amount, currency):
        with as_company(company.id):
            await category.fetch_related("deferred_cogs_account")
        Account = get_model("Account")
        cogs = category.expense_account or await Account.resolve_role(
            "default_expense", company_id=company.id, required=True
        )
        deferred = category.deferred_cogs_account or await Account.resolve_role(
            "deferred_cogs", company_id=company.id, required=True
        )
        amount = abs(delta_amount)
        label = f"Deferred COGS: {product.name}"
        if delta_amount > 0:
            lines = [
                {"account": cogs, "debit": amount, "credit": 0.0, "label": label},
                {"account": deferred, "debit": 0.0, "credit": amount, "label": label},
            ]
        else:
            lines = [
                {"account": deferred, "debit": amount, "credit": 0.0, "label": label},
                {"account": cogs, "debit": 0.0, "credit": amount, "label": label},
            ]
        CostLayer = get_model("CostLayer")
        journal = await CostLayer._resolve_inventory_journal(company.id)
        ref = f"DCOGS-{sale_line.order.name}" if sale_line.order else f"DCOGS-SL{sale_line.id}"
        await CostLayer.post_inventory_entry(
            company=company, journal=journal, date=entry_date or await company_today(company),
            reference=ref, lines=lines, narration="Deferred COGS recognition",
            # The entry's link to the line it recognizes for: what the invoice's Cost of
            # Goods Sold button lists, and what makes the entry the sale's to change.
            entry_values={"cogs_sale_line": sale_line.id},
        )

    if delivered_unit_cost is not None:
        await _sync_invoice_line_costs(sale_line, variant, delivered_unit_cost, company)

    if (
        abs(target_qty - prior_qty) >= rounding
        or not money_is_zero(target_amount - prior_amount, currency)
    ):
        # These are system-maintained recognition trackers, not user-editable fields. Once the
        # line is invoiced (qty_invoiced > 0) SaleOrderLine's controlled-edits freeze it, so a
        # plain update from the delivery-validate hook (invoice-before-delivery) is rejected.
        # Elevate: this write is accounting machinery, exactly what the elevate() bypass is for.
        with elevate():
            await sale_line.update(
                deferred_cogs_recognized_qty=target_qty,
                deferred_cogs_recognized_amount=target_amount,
            )


async def _sync_invoice_line_costs(sale_line, variant, stock_unit_cost, company):
    """Make the sale's invoice and credit-note lines report the cost the books recognise.

    An invoice line's margin is reported against its `cost`. Billed from an order, that
    starts as the order's snapshot; once goods have shipped, what this sale's goods cost the
    books is the delivered unit cost, and COGS is recognised at exactly that figure. So it
    is written here — the one place that decides it — every time recognition re-runs (an
    invoice posting, a late delivery, a recost, a return), and the invoice margins add up
    to the gross margin the ledger books. Each line is priced per ITS unit, in ITS
    document's currency on its date.

    Elevated: the figure is accounting machinery, and a posted document's lines are frozen
    to everyone else — the same reason the recognition trackers are written elevated.
    """
    FinancialDocumentLine = get_model("FinancialDocumentLine")
    with elevate():
        lines = await FinancialDocumentLine.filter(
            sale_lines__id=sale_line.id,
            display_type="Product",
            doc_type__in=["Customer Invoice", "Credit Note"],
            doc_state__in=["Draft", "Posted"],
        ).prefetch_related("uom", "financial_document", "financial_document__currency").all()
        for line in lines:
            per_line_unit = stock_unit_cost * await variant.to_stock_uom(1.0, line.uom or sale_line.uom)
            document = line.financial_document
            cost = await amount_in(
                per_line_unit, company.currency, document.currency,
                company_id=company.id, as_of_date=document.date,
            )
            if abs(line.cost - cost) > 1e-9:
                await line.update(cost=cost)


async def _perpetual(company_id):
    return bool(await get_model("CompanyConfig").get_value("perpetual_inventory", company_id, default=False))


async def _rounding(company):
    await company.fetch_related("currency")
    cur = company.currency
    return (cur.rounding if cur else 0.01) or 0.01
