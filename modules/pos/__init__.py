# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


async def post_install():
    """Provision a default register on install so a fresh DB can sell immediately.

    Runs once at install (not on every update). Idempotent guard anyway. Done in
    code rather than data.yaml because a register *requires* a Warehouse, which
    inventory creates in code (no stable identifier to reference from data); the
    seeded journals/accounts (sale_journal, cash_journal, revenue_product_sales, …)
    are looked up by their stable identifiers.
    """
    PosRegister = get_model("PosRegister")
    if await PosRegister.filter().exists():
        return

    Journal = get_model("Journal")
    Account = get_model("Account")
    Warehouse = get_model("Warehouse")
    Location = get_model("Location")
    PosTenderType = get_model("PosTenderType")

    sale_journal = await Journal.filter(identifier="sale_journal").first()
    cash_journal = await Journal.filter(identifier="cash_journal").first()
    income = await Account.filter(identifier="revenue_product_sales").first()
    suspense = await Account.filter(identifier="suspense_account").first()
    customer_loc = (
        await Location.filter(identifier="location_customers").first()
        or await Location.filter(location_type="Customer").first()
    )

    if not (sale_journal and cash_journal and income):
        return

    # The register belongs to the company that owns the shipped sale journal (a Journal's
    # company is required), and sells from THAT company's main warehouse — not whichever
    # warehouse the database returned first, which on a multi-company install could be
    # another company's and be refused as a cross-company reference.
    company_id = sale_journal.company_id
    warehouse = await Warehouse.main_for_company(company_id)

    # Without a warehouse a register can't function; leave it to manual setup.
    if not warehouse:
        return

    cash_tender = await PosTenderType.filter(kind="Cash").first()
    if not cash_tender:
        cash_tender = await PosTenderType.create(
            name="Cash",
            kind="Cash",
            journal=cash_journal.id,
            is_cash=True,
            company=company_id,
        )

    await PosRegister.create(
        name="Main Register",
        code="R1",
        company=company_id,
        warehouse=warehouse.id,
        customer_location=customer_loc.id if customer_loc else None,
        sale_journal=sale_journal.id,
        invoice_journal=sale_journal.id,
        sales_account=income.id,
        cash_difference_account=suspense.id if suspense else None,
        tender_types=[["link", cash_tender.id]],
    )

    # Backfill POS tenders for any payment provider already enabled before POS was
    # installed (the on-enable hook covers the other order).
    await get_model("Integration").pos_provision_enabled_providers()
