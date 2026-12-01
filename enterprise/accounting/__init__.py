# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
# Accounting module initialization
from fullfinity.engine.base import *


async def _ensure_report_menus():
    """Reconcile financial-report Reports-menu entries.

    Standard (is_system) reports — the built-in statements AND statutory variants like the
    UK P&L — are surfaced through the curated Reports menus, which resolve to the right
    variant at runtime. They must NOT carry their own auto-menu (that produced duplicates:
    "Profit & Loss" + "Profit & Loss (UK Statutory)"). Because the seeds use
    ``apply_once: true``, a module update won't re-write an existing report, so old
    instances keep the stale duplicate until we remove it here.
    """
    FinancialReport = get_model("FinancialReport")

    # Strip any auto-menu from every standard report (built-in + statutory).
    for rep in await FinancialReport.filter(is_system=True).all():
        await rep._remove_report_menu()
        if rep.show_in_menu:
            await rep.update(show_in_menu=False)

    # Ensure auto-menus exist for user-created custom reports (the only ones that get one).
    for rep in await FinancialReport.filter(is_system=False, show_in_menu=True, active=True).all():
        await rep._sync_report_menu()


async def post_install():
    await _ensure_report_menus()

    from fullfinity.engine.middleware import get_param

    try:
        demo = await get_param("demo")
    except Exception:
        return
    if demo != "true":
        return

    await _create_demo_accounting()


async def _create_demo_accounting():
    """Give the demo its commissions and a reconciled bank statement, made the way the
    product makes them: invoices posted and paid (the commission engine reacts to both),
    payments recorded through Record Payment, and the statement matched by the bank
    reconciliation's own auto-match. Data files (demo/) hold the plans and the statements;
    this runs after them, and after invoicing's own demo posting."""
    from datetime import timedelta

    FinancialDocument = get_model("FinancialDocument")

    async def doc(identifier):
        return await FinancialDocument.filter(identifier=identifier).first()

    # Posting earns the Account Executive plan's commission on each invoice.
    for identifier in ("demo_invoice_clearview_001", "demo_invoice_oasis_001"):
        invoice = await doc(identifier)
        if invoice and invoice.state == "Draft":
            await invoice.post()

    # Money that moved through the bank last month, recorded as a bookkeeper does. Tanaka
    # paying in full earns the Collections Bonus.
    async def pay_in_full(identifier, days_ago):
        document = await doc(identifier)
        if not document or document.state != "Posted" or document.payment_status != "Unpaid":
            return
        wizard = await get_model("RecordPaymentWizard").new(
            {}, True, ctx={"default_financial_document": document.id}
        )
        # The document's own company's day — the demo's "last month" is theirs.
        wizard.date = await company_today(document.company_id) - timedelta(days=days_ago)
        await wizard.action_confirm()

    await pay_in_full("demo_bill_ironbark_001", 20)
    await pay_in_full("demo_invoice_tanaka_001", 12)

    # Commissions move along their own workflow: Clearview's is settled, Oasis's is
    # approved for the next pay run, Tanaka's bonus is still awaiting review.
    Commission = get_model("Commission")
    clearview = await doc("demo_invoice_clearview_001")
    oasis = await doc("demo_invoice_oasis_001")
    if clearview:
        settled = await Commission.filter(invoice=clearview.id, state="Draft").all()
        if settled:
            await Commission.action_confirm(settled)
            await Commission.action_mark_paid(settled)
    if oasis:
        approved = await Commission.filter(invoice=oasis.id, state="Draft").all()
        if approved:
            await Commission.action_confirm(approved)

    # Last month's statement: book the wire fee to its category, let auto-match pair the
    # rest with the payments above, and close it.
    BankStatement = get_model("BankStatement")
    statement = await BankStatement.filter(identifier="demo_bank_statement_previous").first()
    if not statement or statement.state != "Draft":
        return
    await statement.fetch_related("lines")
    for line in statement.lines or []:
        if line.status == "Unmatched" and line.account_id:
            await line.action_post()
    reconciliation = await get_model("BankReconciliationData").new(
        {
            "journal": statement.journal_id,
            "date_from": statement.date_from,
            "date_to": statement.date_to,
            "company": statement.company_id,
        },
        True,
    )
    await reconciliation.action_auto_match()
    await statement.action_start_processing()
    await statement.action_mark_reconciled()


async def post_update():
    await _ensure_report_menus()
