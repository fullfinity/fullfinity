# SPDX-License-Identifier: Apache-2.0
"""Vendor-bill purchase price / FX variance reconciliation engine.

Not a model (``_`` prefix keeps it out of model discovery) — pure helpers driven by the
FinancialDocument and Transfer hooks in this module.

A receipt values goods at the PO price at the receipt-date exchange rate and freezes
that cost (inventory is a non-monetary asset — never retranslated, IAS 21). The vendor
bill may land at a different price and/or FX rate, leaving a residual in the GR/IR
clearing account. Reconciliation resolves that residual:

- **price variance** revalues on-hand stock (a value-only Adjustment cost layer) and
  expenses the consumed portion to COGS — for goods carried at actual cost. Goods held at
  a standard cost (`CostLayer.carries_actual_cost` is the one answer) keep it: the whole
  difference is the purchase price variance (the ``purchase_price_variance`` role — the
  same account a landed cost on standard goods goes to);
- **FX-rate variance** goes to the exchange gain/loss account in P&L — never inventory;
- the **GR/IR residual** is cleared so PO ↔ receipt ↔ bill nets to zero.

It is driven per *bill line* and is idempotent: each bill line records how much of its
quantity has already been recognized (``variance_reconciled_qty``) plus the exact amounts
booked, so it can be triggered from *both* the bill-post and receipt-validate hooks
(whichever completes the match), recognizes only newly-matched quantity, never double
posts on a re-post, and reverses cleanly on cancel — regardless of bill/receipt order or
partial/multiple bills.

Purchased kits are handled too. A kit is a phantom (``track_inventory`` False), so the
base perpetual retarget skips its bill line — the component receipts credit GR/IR but the
bill never clears it, double-counting the cost (inventory via components + expense via the
bill). For a kit bill line we post a correcting entry that moves the component receipt cost
out of the expense line into GR/IR (Dr GR/IR per component account / Cr Expense), clearing
GR/IR and leaving only the real variance (bill price − component cost) in P&L. Components
are not individually revalued (the residual stays in P&L) — a books-correct treatment that
keeps the kit reconciliation cleanly reversible.
"""

from fullfinity.engine.utils import round_float, rounding_to_digits

from fullfinity.engine.base import (
    get_model, get_app_config, ConfigurationError, t, elevate, company_today, company_date,
)


async def _record_progress(bill_line, **vals):
    """Write the variance trackers onto a bill line.

    They are system-maintained progress markers, not user-editable values, and the line is
    already frozen by then: reconciliation runs AFTER the bill posts (and again when a later
    receipt is validated), and a posted line's controlled-edits lock refuses a plain write — so
    the post rolled back with "'Variance Reconciled Qty' is locked". Elevated, as the
    accounting machinery this is.
    """
    with elevate():
        await bill_line.update(**vals)


async def reconcile_bill_line(bill_line):
    """Recognize any newly-matched purchase variance for one posted vendor-bill line."""
    await bill_line.fetch_related("financial_document", "product", "purchase_lines")
    doc = bill_line.financial_document
    if not doc or doc.state != "Posted" or doc.type not in ("Vendor Bill", "Debit Note"):
        return
    variant = bill_line.product
    if not variant:
        return
    await variant.fetch_related("product")
    product = variant.product
    # A kit is a phantom (track_inventory False) but IS purchasable and billable — it
    # reconciles through its tracked components (see _reconcile_kit).
    if not product or (not product.track_inventory and not product.is_kit):
        return
    await doc.fetch_related("company")
    company = doc.company
    if not company or not await _perpetual(company.id):
        return
    # A quantity-only item was received at no value, so there is no receipt cost for the
    # bill to vary from — its bill books to its own account (see the GR/IR retarget).
    if not product.is_kit and not await get_model("CostLayer").carries_value(variant, company):
        return
    po_lines = bill_line.purchase_lines or []
    if not po_lines:
        return
    po_line = po_lines[0]
    if doc.type == "Debit Note" and bill_line.reversed_line_id:
        # A debit note made by reversing a bill un-bills the goods; none go back.
        await _reconcile_reversal(bill_line, doc, company, product)
        return
    if doc.type == "Debit Note":
        # A debit note REVERSES a bill for goods sent back. It is not a second bill: run
        # through the bill logic it claimed the order line's received quantity (so the real
        # bill found nothing left to match) and booked its refund as a price rise.
        if not product.is_kit:
            await _reconcile_debit_note(bill_line, doc, company, po_line, variant, product)
        return
    if product.is_kit:
        await _reconcile_kit(bill_line, doc, company, po_line, product)
    else:
        await _reconcile_simple(bill_line, doc, company, po_line, variant, product)


async def reverse_bill_line(bill_line):
    """Back out a bill line's previously-posted variance (on bill cancel)."""
    if bill_line.reversed_line_id and bill_line.variance_reversed_qty > 0:
        await _restore_reversal(bill_line)
        return
    qty = bill_line.variance_reconciled_qty
    val = bill_line.variance_valuation_amount
    cogs = bill_line.variance_cogs_amount
    ppv = bill_line.variance_ppv_amount
    fx = bill_line.variance_fx_amount
    if qty <= 0 and val == 0 and cogs == 0 and ppv == 0 and fx == 0:
        return

    await bill_line.fetch_related("financial_document", "product", "purchase_lines")
    doc = bill_line.financial_document
    variant = bill_line.product
    await variant.fetch_related("product")
    product = variant.product
    await doc.fetch_related("company")
    company = doc.company

    if product and product.is_kit:
        await _reverse_kit(bill_line, doc, company, product, qty)
        return

    # Post the exact negation of what was booked. The revaluation comes back out of the
    # stock still holding it; whatever of it has since been sold comes out of cost of sales.
    po_lines = bill_line.purchase_lines or []
    valuation_back, expensed_back = 0.0, 0.0
    if val and po_lines:
        layers = await _receipt_layers(po_lines[0], variant)
        valuation_back, expensed_back = await get_model("CostLayer").apply_value_adjustment(
            variant, company, -val, layers,
        )
    elif val:
        expensed_back = -val
    await _post_variance(
        company, product,
        valuation=valuation_back, cogs=-cogs + expensed_back, fx=-fx, ppv=-ppv,
        reference=f"PV-REV-{doc.number}",
        narration="Reversal of vendor bill purchase price / exchange variance",
        entry_date=await company_today(company),
    )
    await _record_progress(
        bill_line,
        variance_reconciled_qty=0.0,
        variance_valuation_amount=0.0,
        variance_cogs_amount=0.0,
        variance_ppv_amount=0.0,
        variance_fx_amount=0.0,
    )


# ------------------------------------------------------------------------- reversal

async def _reversed_off_qty(bill_line):
    """Stock units of a bill line that posted reversals have taken back."""
    await bill_line.fetch_related("reversal_lines", "reversal_lines__financial_document")
    return sum(
        line.variance_reversed_qty
        for line in bill_line.reversal_lines or []
        if line.financial_document and line.financial_document.state == "Posted"
    )


async def _reconcile_reversal(debit_line, doc, company, product):
    """Undo what the reversed bill line booked, for the quantity this debit note takes back.

    No goods move: the debit note un-bills them, so they are received-not-billed again.
    Its own entry credits GR/IR at the bill's price; the bill had also cleared the gap
    between that price and the receipt cost into the goods (or cost of sales, the purchase
    price variance, an exchange difference). That clearing comes back out here, in
    proportion to the matched quantity taken back — leaving GR/IR at the receipt cost and
    the stock at what it was received at, as before the bill. The quantity taken back
    leaves the bill line's open quantity, so the next bill matches those goods instead.
    The part of a bill line not yet matched to a receipt is taken back first: nothing was
    booked for it.
    """
    if debit_line.variance_reversed_qty > 0:
        return  # already done for this posting
    original = await get_model("FinancialDocumentLine").filter(
        id=debit_line.reversed_line_id
    ).prefetch_related("financial_document", "product", "purchase_lines", "account").first()
    if not original or not original.financial_document or original.financial_document.type != "Vendor Bill":
        return
    rounding = await _rounding(company)
    taken = await _bill_stock_qty(debit_line, debit_line.quantity)
    if taken <= rounding:
        return
    billed = await _bill_stock_qty(original, original.quantity)
    matched = original.variance_reconciled_qty
    still_open = max(0.0, billed - matched - await _reversed_off_qty(original))
    unmatched_part = min(taken, still_open)
    matched_part = min(taken - unmatched_part, matched)

    val = cogs = ppv = fx = 0.0
    if matched_part > rounding and matched > 0:
        share = matched_part / matched
        val = round_float(original.variance_valuation_amount * share, rounding=rounding)
        cogs = round_float(original.variance_cogs_amount * share, rounding=rounding)
        ppv = round_float(original.variance_ppv_amount * share, rounding=rounding)
        fx = round_float(original.variance_fx_amount * share, rounding=rounding)
        if product.is_kit:
            cogs = await _post_kit_unclearing(
                original, company, product, matched_part, f"PV-{doc.number}", doc.date,
            )
        else:
            valuation_back, expensed_back = 0.0, 0.0
            po_lines = original.purchase_lines or []
            if val and po_lines:
                layers = await _receipt_layers(po_lines[0], original.product)
                valuation_back, expensed_back = await get_model("CostLayer").apply_value_adjustment(
                    original.product, company, -val, layers,
                )
            elif val:
                expensed_back = -val
            await _post_variance(
                company, product,
                valuation=valuation_back, cogs=-cogs + expensed_back, fx=-fx, ppv=-ppv,
                reference=f"PV-{doc.number}",
                narration="Reversal of vendor bill purchase price / exchange variance",
                entry_date=doc.date,
            )
        await _record_progress(
            original,
            variance_reconciled_qty=matched - matched_part,
            variance_valuation_amount=original.variance_valuation_amount - val,
            variance_cogs_amount=original.variance_cogs_amount - cogs,
            variance_ppv_amount=original.variance_ppv_amount - ppv,
            variance_fx_amount=original.variance_fx_amount - fx,
        )
    else:
        matched_part = 0.0
    await _record_progress(
        debit_line,
        variance_reversed_qty=taken,
        variance_reconciled_qty=matched_part,
        variance_valuation_amount=-val,
        variance_cogs_amount=-cogs,
        variance_ppv_amount=-ppv,
        variance_fx_amount=-fx,
    )


async def _restore_reversal(debit_line):
    """Cancelling a reversal gives the bill line its quantity back, and the matching runs
    again for it — booking the variance against the receipts as they stand now."""
    await _record_progress(
        debit_line,
        variance_reversed_qty=0.0,
        variance_reconciled_qty=0.0,
        variance_valuation_amount=0.0,
        variance_cogs_amount=0.0,
        variance_ppv_amount=0.0,
        variance_fx_amount=0.0,
    )
    original = await get_model("FinancialDocumentLine").filter(id=debit_line.reversed_line_id).first()
    if original:
        await reconcile_bill_line(original)


# --------------------------------------------------------------------------- simple

async def _reconcile_simple(bill_line, doc, company, po_line, variant, product):
    layers = await _receipt_layers(po_line, variant)
    received_qty = sum(l.quantity for l in layers)
    if received_qty <= 0:
        return  # not received yet — the receipt-validate hook will recognize it later
    # Everything below is per STOCK unit: layers hold the product's own unit, while the
    # order and bill lines are priced per the unit they were written in (a dozen, a case).
    layer_unit = sum(l.total_cost for l in layers) / received_qty

    rounding = await _rounding(company)
    new_qty = await _newly_matched_qty(bill_line, po_line, received_qty, rounding)
    if new_qty <= rounding:
        return

    bill_rate = doc.exchange_rate or 1.0
    bill_unit_foreign = await _bill_stock_unit(bill_line)
    bill_unit_company = bill_unit_foreign * bill_rate
    po_unit_foreign = await _po_stock_unit(po_line)

    total_var_unit = bill_unit_company - layer_unit
    ppv = 0.0
    if not await get_model("CostLayer").carries_actual_cost(variant):
        # Inventory holds at standard cost — the whole difference is the purchase price
        # variance.
        price_total = 0.0
        cogs = 0.0
        ppv = total_var_unit * new_qty
        fx = 0.0
    else:
        # The exchange difference is the billed price valued at the two rates — the bill's,
        # and the one the goods were received at (the CurrencyRate of the day they arrived,
        # asked for again, never backed out of the layer values). Everything else between
        # the bill and the receipt belongs to the goods: a price difference, and the cents
        # the receipt's per-layer rounding put on them. Backing the receipt rate out of the
        # rounded layer value used to file those cents as an exchange difference — on a bill
        # in the company's own currency, where no exchange rate is involved at all.
        receipt_rate = await _receipt_rate(po_line, layers, company)
        fx_unit = bill_unit_foreign * (bill_rate - receipt_rate)
        price_unit = total_var_unit - fx_unit
        price_total = round_float(price_unit * new_qty, rounding=rounding)
        cogs = 0.0
        fx = fx_unit * new_qty

    valuation = 0.0
    if abs(price_total) >= rounding:
        # The price difference belongs to the goods: folded into the stock still on hand
        # (so it leaves with those units), and the share for units already sold is cost of
        # sales now.
        valuation, expensed = await get_model("CostLayer").apply_value_adjustment(
            variant, company, price_total, layers,
        )
        cogs += expensed

    # Half up at the company currency's step (round_float), never Python's round(), which
    # takes an exact half fils to the even neighbour and reads the float's binary value.
    valuation, cogs, ppv, fx = (round_float(x, rounding=rounding) for x in (valuation, cogs, ppv, fx))
    if all(abs(amount) < rounding for amount in (valuation, cogs, ppv, fx)):
        # Still mark the quantity matched so we don't re-evaluate this slice forever.
        await _record_progress(
            bill_line,
            variance_reconciled_qty=bill_line.variance_reconciled_qty + new_qty
        )
        return

    await _post_variance(
        company, product, valuation, cogs, fx, ppv=ppv,
        reference=f"PV-{doc.number}",
        narration="Vendor bill purchase price / exchange variance",
        entry_date=await _matched_on(doc, layers),
    )
    await _record_progress(
        bill_line,
        variance_reconciled_qty=bill_line.variance_reconciled_qty + new_qty,
        variance_valuation_amount=bill_line.variance_valuation_amount + valuation,
        variance_cogs_amount=bill_line.variance_cogs_amount + cogs,
        variance_ppv_amount=bill_line.variance_ppv_amount + ppv,
        variance_fx_amount=bill_line.variance_fx_amount + fx,
    )


async def _reconcile_debit_note(bill_line, doc, company, po_line, variant, product):
    """Clear what a debit note leaves on GR/IR.

    The goods went back at what they were carried at — the receipt cost, plus (for goods
    carried at actual cost) the price variance the bill folded into them — and GR/IR was
    debited with that. The debit note credits GR/IR at the refund price. Any difference
    between the two is the price variance on goods that are no longer ours: cost of sales
    for goods carried at actual cost; for goods held at standard, the purchase price
    variance — it unwinds the variance the bill booked there.
    """
    layers = await _receipt_layers(po_line, variant)
    received_qty = sum(l.quantity for l in layers)
    if received_qty <= 0:
        return
    rounding = await _rounding(company)
    qty = await _bill_stock_qty(bill_line, bill_line.quantity) - bill_line.variance_reconciled_qty
    if qty <= rounding:
        return

    carried_unit = sum(l.total_cost for l in layers) / received_qty
    absorbs = await get_model("CostLayer").carries_actual_cost(variant)
    if absorbs:
        billed = [bl for bl in await _bill_lines(po_line) if bl.financial_document.type == "Vendor Bill"]
        billed_qty = sum(bl.variance_reconciled_qty for bl in billed)
        if billed_qty > 0:
            carried_unit += sum(
                bl.variance_valuation_amount + bl.variance_cogs_amount for bl in billed
            ) / billed_qty
    refund_unit = await _bill_stock_unit(bill_line) * (doc.exchange_rate or 1.0)
    difference = round_float((carried_unit - refund_unit) * qty, rounding=rounding)
    if abs(difference) < rounding:
        difference = 0.0
    cogs, ppv = (difference, 0.0) if absorbs else (0.0, difference)

    if difference:
        await _post_variance(
            company, product, 0.0, cogs, 0.0, ppv=ppv,
            reference=f"PV-{doc.number}",
            narration="Debit note purchase price variance",
            entry_date=doc.date,
        )
    await _record_progress(
        bill_line,
        variance_reconciled_qty=bill_line.variance_reconciled_qty + qty,
        variance_cogs_amount=bill_line.variance_cogs_amount + cogs,
        variance_ppv_amount=bill_line.variance_ppv_amount + ppv,
    )


async def _receipt_rate(po_line, layers, company):
    """The rate the goods were received at: 1 unit of the order's currency in company
    currency on the day the first of them arrived (`_receipt_unit_cost` prices a receipt at
    the rate of the day it arrives)."""
    await po_line.fetch_related("order")
    currency_id = po_line.order.currency_id if po_line.order else None
    await company.fetch_related("currency")
    if not currency_id or currency_id == company.currency_id:
        return 1.0
    arrived = min((l.valuation_date for l in layers if l.valuation_date), default=None)
    on = await company_date(arrived, company) if arrived else await company_today(company)
    return await get_model("CurrencyRate").get_rate(currency_id, company.id, on, required=True)


async def _matched_on(doc, layers):
    """The day a bill line's variance is recognized: when bill and receipt are BOTH in —
    the bill's date, or the receipt's when the goods arrived after it. Every day here is the
    bill's company's: the receipt's is the company's date of the instant it arrived."""
    received = max((l.valuation_date for l in layers if l.valuation_date), default=None)
    received_on = await company_date(received, doc.company_id) if received else None
    if received_on and doc.date and received_on > doc.date:
        return received_on
    return doc.date or received_on or await company_today(doc.company_id)


# ----------------------------------------------------------------------------- kit

async def _kit_component_cost(po_line, product, company):
    """Receipt cost of one kit's worth of components, grouped by the GR/IR account the
    component receipts credited, plus how many whole kits have been received.

    Returns ``(received_kits, {grir_account_id: (account, cost_per_kit)})`` — or
    ``(None, {})`` when the kit isn't fully received yet (a component still missing).
    """
    Bom = get_model("Bom")
    await po_line.fetch_related("product_variant")
    bom = await Bom.find_bom(product=product.id, product_variant=po_line.product_variant)
    if not bom:
        return None, {}
    components = await bom.get_flattened_components(po_line.product_variant)
    if not components:
        return None, {}

    received_kits = None
    by_grir = {}
    for variant_id, qty_per_unit in components.items():
        if qty_per_unit <= 0:
            continue
        layers = await _receipt_layers_for_variant(po_line, variant_id)
        comp_qty = sum(l.quantity for l in layers)
        comp_value = sum(l.total_cost for l in layers)
        if comp_qty <= 0:
            return None, {}  # a component not received yet — wait for the receipt hook
        category = await _variant_category(variant_id, company)
        # Category override, else the grni role — both the bill's company's.
        grir = category.grni_account or await get_model("Account").resolve_role(
            "grni", company_id=company.id
        )
        cost_per_kit = (comp_value / comp_qty) * qty_per_unit
        if grir.id in by_grir:
            acct, cpk = by_grir[grir.id]
            by_grir[grir.id] = (acct, cpk + cost_per_kit)
        else:
            by_grir[grir.id] = (grir, cost_per_kit)
        kits = comp_qty / qty_per_unit
        received_kits = kits if received_kits is None else min(received_kits, kits)
    return received_kits, by_grir


async def _reconcile_kit(bill_line, doc, company, po_line, product):
    """A kit is billed at one price but received as its components, and its (phantom) bill
    line is NOT retargeted to GR/IR by the base posting — it lands in the expense account.
    So the component receipts leave a credit in GR/IR that the bill never clears, and the
    kit cost is double-counted (inventory via components + expense via the bill).

    Correct it by moving the component receipt cost out of the expense line into GR/IR:
    Dr GR/IR (component cost, per component account) / Cr Expense. That clears GR/IR to
    zero and leaves only the true variance (bill price − component cost) in P&L.
    """
    rounding = await _rounding(company)
    received_kits, by_grir = await _kit_component_cost(po_line, product, company)
    if not received_kits or received_kits <= 0 or not by_grir:
        return

    new_qty = await _newly_matched_qty(bill_line, po_line, received_kits, rounding)
    if new_qty <= rounding:
        return

    expense = bill_line.account  # where the base posted the un-retargeted kit line
    if not expense:
        return

    legs, total = [], 0.0
    for grir, cost_per_kit in by_grir.values():
        amount = round_float(cost_per_kit * new_qty, rounding=rounding)
        if abs(amount) < rounding:
            continue
        legs.append(_leg(grir, amount))  # Dr GR/IR — clear the component receipt credit
        total += amount
    total = round_float(total, rounding=rounding)
    if legs:
        legs.append(_leg(expense, -total))  # Cr Expense — remove the double-count
        journal = await _inventory_journal(company.id)
        await get_model("CostLayer").post_inventory_entry(
            company=company, journal=journal, date=doc.date or await company_today(company),
            reference=f"PV-{doc.number}", lines=legs,
            narration="Vendor bill kit GR/IR clearing",
        )
    await _record_progress(
        bill_line,
        variance_reconciled_qty=bill_line.variance_reconciled_qty + new_qty,
        variance_cogs_amount=bill_line.variance_cogs_amount + total,
    )


async def _reverse_kit(bill_line, doc, company, product, qty):
    """Reverse a kit bill line's GR/IR clearing (on cancel). Receipt layers persist through
    a bill cancel, so the component split is recomputed and negated."""
    if not bill_line.purchase_lines:
        return
    await _post_kit_unclearing(bill_line, company, product, qty, f"PV-REV-{doc.number}", None)
    await _record_progress(bill_line, variance_reconciled_qty=0.0, variance_cogs_amount=0.0)


async def _post_kit_unclearing(bill_line, company, product, qty, reference, entry_date):
    """Post the negation of a kit bill line's GR/IR clearing for `qty` kits; returns the
    amount the clearing had moved (what it no longer moves)."""
    po_lines = bill_line.purchase_lines or []
    if not po_lines:
        return 0.0
    rounding = await _rounding(company)
    _, by_grir = await _kit_component_cost(po_lines[0], product, company)
    expense = bill_line.account
    legs, total = [], 0.0
    for grir, cost_per_kit in by_grir.values():
        amount = round_float(cost_per_kit * qty, rounding=rounding)
        if abs(amount) < rounding:
            continue
        legs.append(_leg(grir, -amount))  # Cr GR/IR — undo the clearing
        total += amount
    if legs and expense:
        legs.append(_leg(expense, round_float(total, rounding=rounding)))  # Dr Expense — restore the cost
        journal = await _inventory_journal(company.id)
        await get_model("CostLayer").post_inventory_entry(
            company=company, journal=journal, date=entry_date or await company_today(company),
            reference=reference, lines=legs,
            narration="Reversal of vendor bill kit GR/IR clearing",
        )
    return round_float(total, rounding=rounding)


# ------------------------------------------------------------------------- posting

async def _post_variance(company, product, valuation, cogs, fx, reference, narration,
                         category=None, entry_date=None, ppv=0.0):
    """Post one balanced variance entry (amounts in company currency).

    A positive amount means 'extra cost': Dr the destination / Cr GR/IR. Negatives
    reverse. FX is routed to the exchange loss (positive) or gain (negative) account;
    ``ppv`` — the price variance on goods held at standard — to the purchase price
    variance role.
    The subledger side of ``valuation`` is the caller's — it was folded into the goods by
    `CostLayer.apply_value_adjustment`, which is also what split it from the share already
    sold.
    """
    rounding = await _rounding(company)
    if category is None:
        category = await _product_category(product, company)
    Account = get_model("Account")
    # Category accounts are optional overrides; fall back to the matching role (mapping →
    # chart). resolve_role raises a clear "Key Accounts" error only if the chart has no
    # account of the right kind at all.
    grir = category.grni_account or await Account.resolve_role(
        "grni", company_id=company.id
    )

    legs = []
    net = 0.0

    if abs(valuation) >= rounding:
        acct = category.stock_valuation_account or await Account.resolve_role(
            "stock_valuation", company_id=company.id
        )
        legs.append(_leg(acct, valuation))
        net += valuation

    if abs(cogs) >= rounding:
        acct = category.expense_account or await Account.resolve_role(
            "default_expense", company_id=company.id
        )
        legs.append(_leg(acct, cogs))
        net += cogs

    if abs(ppv) >= rounding:
        acct = await Account.resolve_role("purchase_price_variance", company_id=company.id)
        legs.append(_leg(acct, ppv))
        net += ppv

    if abs(fx) >= rounding:
        # Resolves the currency_exchange_gain/loss role (raises a clear "Key Accounts"
        # error itself if the chart has no such account) — never returns None here.
        acct = await _exchange_account(company.id, is_loss=fx > 0)
        legs.append(_leg(acct, fx))
        net += fx

    if not legs:
        return
    legs.append(_leg(grir, -round_float(net, rounding=rounding)))  # clear the GR/IR residual

    journal = await _inventory_journal(company.id)
    await get_model("CostLayer").post_inventory_entry(
        company=company, journal=journal, date=entry_date or await company_today(company),
        reference=reference, lines=legs, narration=narration,
    )


# ------------------------------------------------------------------------ helpers

def _leg(account, amount):
    """A journal leg from a signed amount: positive → debit, negative → credit. Rounded to the
    company's precision by `CostLayer.post_inventory_entry`, which posts it."""
    if amount >= 0:
        return {"account": account, "debit": amount, "credit": 0.0, "label": "Purchase variance"}
    return {"account": account, "debit": 0.0, "credit": -amount, "label": "Purchase variance"}


def _net_unit(line):
    """Net (discounted, pre-tax) unit price in the line's own currency."""
    qty = line.quantity
    if qty and line.subtotal is not None:
        return line.subtotal / qty
    return line.unit_price


async def _bill_stock_qty(bill_line, qty):
    """``qty`` written in a bill line's unit, in the product's stock unit."""
    await bill_line.fetch_related("uom", "product")
    if not bill_line.product:
        return qty
    return await bill_line.product.to_stock_uom(qty, bill_line.uom)


async def _bill_stock_unit(bill_line):
    """A bill line's net unit price per STOCK unit, in its own currency."""
    per_line_unit = await _bill_stock_qty(bill_line, 1.0)
    unit = _net_unit(bill_line)
    return unit / per_line_unit if per_line_unit else unit


async def _po_stock_unit(po_line):
    """An order line's net unit price per STOCK unit, in the order's currency."""
    await po_line.fetch_related("uom", "product_variant")
    unit = _net_unit(po_line)
    if not po_line.product_variant:
        return unit
    per_line_unit = await po_line.product_variant.to_stock_uom(1.0, po_line.uom)
    return unit / per_line_unit if per_line_unit else unit


async def _newly_matched_qty(bill_line, po_line, received_qty, rounding):
    """Quantity (stock units) of this bill line not yet reconciled and now backed by a
    receipt, capped so the PO line never reconciles more than it received."""
    already_on_po = await _po_line_reconciled_qty(po_line)
    available = received_qty - already_on_po
    remaining_on_bill = (
        await _bill_stock_qty(bill_line, bill_line.quantity)
        - bill_line.variance_reconciled_qty
        - await _reversed_off_qty(bill_line)
    )
    return max(0.0, min(remaining_on_bill, available))


async def _bill_lines(po_line):
    await po_line.fetch_related("bill_lines", "bill_lines__financial_document")
    return list(po_line.bill_lines or [])


async def _po_line_reconciled_qty(po_line):
    # Bills only: a debit note's reconciled quantity is goods sent BACK, not a claim on
    # what was received.
    return sum(
        bl.variance_reconciled_qty
        for bl in await _bill_lines(po_line)
        if bl.financial_document and bl.financial_document.type != "Debit Note"
    )


async def _receipt_layers(po_line, variant):
    return await _receipt_layers_for_variant(po_line, variant.id)


async def _receipt_layers_for_variant(po_line, variant_id):
    await po_line.fetch_related("transfer_plans")
    transfer_ids = []
    for plan in po_line.transfer_plans or []:
        await plan.fetch_related("transfer")
        if plan.transfer:
            transfer_ids.append(plan.transfer.id)
    if not transfer_ids:
        return []
    CostLayer = get_model("CostLayer")
    return await CostLayer.filter(
        transfer__in=transfer_ids, product_variant=variant_id,
        move_type="Receipt", quantity__gt=0,
    ).all()


async def _perpetual(company_id):
    return bool(await get_model("CompanyConfig").get_value("perpetual_inventory", company_id, default=False))


def _digits(rounding):
    """Decimals of a currency rounding step (0.01 → 2, 0.001 → 3, 1 → 0)."""
    return rounding_to_digits(rounding, default=2)


async def _rounding(company):
    await company.fetch_related("currency")
    cur = company.currency
    return (cur.rounding if cur else 0.01) or 0.01


async def _variant_category(variant_id, company):
    """A kit component's category, read as ``company`` (`CostLayer.posting_category`)."""
    variant = await get_model("ProductVariant").filter(id=variant_id).prefetch_related("product").first()
    category = await get_model("CostLayer").posting_category(
        variant.product.category_id if variant and variant.product else None, company.id
    )
    if not category:
        raise ConfigurationError("A kit component has no category with inventory accounts.")
    return category


async def _product_category(product, company):
    """The product's category, read as ``company`` (`CostLayer.posting_category`)."""
    category = await get_model("CostLayer").posting_category(product.category_id, company.id)
    if not category:
        raise ConfigurationError(
            t(
                "Product '{name}' has no category, so its vendor-bill variance cannot be "
                "booked. Assign a category with inventory accounts.",
                name=product.name,
            )
        )
    return category


async def _inventory_journal(company_id):
    # Resolve without forcing setup: the configured override → the company's first
    # Miscellaneous journal → any. Only raise if the DB has no Miscellaneous journal at
    # all (accounting isn't set up), not merely because this setting is blank. Mirrors
    # CostLayer._resolve_inventory_journal so both inventory-posting paths land the same
    # journal.
    journal = await get_model("Journal").resolve_default(
        company_id, "Miscellaneous", config_key="inventory_journal"
    )
    if not journal:
        raise ConfigurationError(
            "Automated inventory valuation is enabled but no Miscellaneous journal "
            "exists to post to. Add one in Accounting, or turn off Automated Inventory "
            "Valuation in Settings → Inventory."
        )
    return journal


async def _exchange_account(company_id, is_loss):
    role = "currency_exchange_loss" if is_loss else "currency_exchange_gain"
    # Resolve the role (per-company mapping → chart fallback) instead of a bare identifier
    # match, so a renamed/custom chart still lands the right account.
    return await get_model("Account").resolve_role(role, company_id=company_id)
