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
    if await PosRegister.filter().first():
        return

    Journal = get_model("Journal")
    Account = get_model("Account")
    Warehouse = get_model("Warehouse")
    Location = get_model("Location")
    Company = get_model("Company")
    PosTenderType = get_model("PosTenderType")

    warehouse = await Warehouse.filter().first()
    sale_journal = await Journal.filter(identifier="sale_journal").first()
    cash_journal = await Journal.filter(identifier="cash_journal").first()
    income = await Account.filter(identifier="revenue_product_sales").first()
    suspense = await Account.filter(identifier="suspense_account").first()
    customer_loc = (
        await Location.filter(identifier="location_customers").first()
        or await Location.filter(location_type="Customer").first()
    )

    # Without these a register can't function; leave it to manual setup.
    if not (warehouse and sale_journal and cash_journal and income):
        return

    await sale_journal.fetch_related("company")
    await warehouse.fetch_related("company")
    company = sale_journal.company or warehouse.company or await Company.filter().first()
    company_id = company.id if company else None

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
        tender_types=[["L", cash_tender.id]],
    )

    # Backfill POS tenders for any payment provider already enabled before POS was
    # installed (the on-enable hook covers the other order).
    await get_model("Integration").pos_provision_enabled_providers()
