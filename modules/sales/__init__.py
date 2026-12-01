# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


async def post_install():
    await _align_default_pricelist_currency()
    await _confirm_demo_orders()


async def _align_default_pricelist_currency():
    """Re-point a USD `default_pricelist` at the company's own base currency.

    The seed itself no longer names a currency — `data/data.yaml` omits the field so
    `Pricelist.currency`'s own default resolves the installing company's base currency at
    create time. This hook is the repair path for the databases that predate that: the seed
    was authored in USD, and `apply_once` means a re-install skips re-creating it, so a
    database whose seed survived from an earlier version still carries the wrong currency.

    Why it matters: `SaleOrder.currency` is `related_field="pricelist__currency"` and
    `get_default_pricelist()` hands every company without a pricelist of its own that
    shipped seed. A GBP company quoting in USD is not cosmetic — a sale line snapshots its
    cost from a product priced in GBP, which needs a GBP→USD rate that a fresh install does
    not have, so the demo import died outright on the missing rate.

    Runs once, from `post_install` — never `post_update` — so an upgrade cannot walk over a
    currency someone has since chosen. The USD guard covers a re-install onto a database
    where the seed survived with a deliberate currency.
    """
    Pricelist = get_model("Pricelist")

    seed = await Pricelist.filter(identifier="default_pricelist").include_archived().first()
    if seed is None:
        return

    # The company being acted for, falling back to the only company a fresh install has.
    # A module install runs with no company selection, so this resolves through
    # `get_user_company`'s last fallback (lowest-id company) on the CLI path.
    company_currency = await get_user_company_currency(None)
    if company_currency is None:
        return

    await seed.fetch_related("currency")
    if seed.currency and seed.currency.name != "USD":
        # Someone chose this. Leave it alone.
        return
    if seed.currency_id == company_currency.id:
        return

    await seed.update(currency=company_currency.id)


async def _confirm_demo_orders():
    """Confirm selected demo sale orders to trigger delivery order creation."""
    from fullfinity.engine.middleware import get_param

    try:
        demo = await get_param("demo")
    except Exception:
        return
    if demo != "true":
        return

    SaleOrder = get_model("SaleOrder")

    # Confirm the historical demo orders (dated weeks-to-months back in the demo YAML) so
    # sales analysis shows a real multi-month trend. The recent quotes/sent orders stay open
    # for pipeline variety.
    demo_order_identifiers = [
        "demo_order_pinnacle_001",
        "demo_order_northwind_001",
        "demo_order_tanaka_001",
        "demo_order_whitfield_001",
        "demo_order_chen_001",
    ]
    for identifier in demo_order_identifiers:
        order = await SaleOrder.filter(identifier=identifier).first()
        if order and order.state == "Quote":
            await order.action_confirm()

    # Two of them have been billed in full, so the demo shows orders at the end of their
    # life, not only at the start. (Tanaka's is also delivered and closed — by
    # sale_inventory, since closing an order needs its delivery done.)
    await _invoice_demo_order("demo_order_chen_001")
    await _invoice_demo_order("demo_order_tanaka_001")


async def _invoice_demo_order(identifier):
    """Bill a confirmed demo order the way a salesperson does — Create Invoice, then post
    it. Skipped when the order has nothing to invoice yet (already billed on an earlier
    install, or billed on delivery and not delivered)."""
    SaleOrder = get_model("SaleOrder")
    order = await SaleOrder.filter(identifier=identifier).first()
    if not order or order.state != "Confirmed" or order.invoice_status != "To Invoice":
        return
    wizard = await get_model("CreateInvoiceWizard").new({"order": order.id, "invoice_type": "Regular"})
    await wizard.action_create_invoice()

    await order.fetch_related("lines")
    line_ids = [line.id for line in order.lines or []]
    invoice_lines = (
        await get_model("FinancialDocumentLine")
        .filter(sale_lines__id__in=line_ids)
        .prefetch_related("financial_document")
        .all()
    )
    for document in {il.financial_document.id: il.financial_document for il in invoice_lines}.values():
        if document.state == "Draft":
            await document.post()
