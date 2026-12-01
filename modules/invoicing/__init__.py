# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


async def post_install():
    """Give EVERY existing company its invoicing setup, then post demo data.

    Runs once, right after invoicing's tables and `data/` are loaded. Its job is to make
    the seeded, company-less data belong to somebody — and to do that for every company,
    not just one. A fresh signup has a single company, but installing invoicing into a DB
    that already has several used to set up only the first: the others got no journals at
    all (the seeded company-less journals were consumed by company #1), which surfaced
    later as a hard "no Miscellaneous journal exists to post to" on their first receipt.

    It deliberately does NOT pre-fill the default-account settings. Those are OVERRIDES:
    left blank they resolve live through `Account.resolve_role` (per-company Key Accounts
    mapping → chart fallback), which is per-company and honours a customer's imported
    chart. Pinning them here wrote a GLOBAL CompanyConfig row that every company inherited
    and that silently beat their own Key Accounts mapping.
    """
    Company = get_model("Company")
    Journal = get_model("Journal")

    companies = await Company.filter().order_by("id ASC").all()
    if not companies:
        return

    # The seeded journals (data/journals.yaml) ship company-less. Give them to the first
    # company; every other company gets its own set from setup_invoicing_defaults below.
    journals_without_company = await Journal.filter(company__isnull=True).all()
    for journal in journals_without_company:
        journal.company = companies[0]
        await journal.save()

    # Chart + journals + role mappings, per company. Idempotent, so the first company
    # (which just adopted the seeded journals) is a no-op for the journal step.
    Configuration = get_model("Configuration")
    for company in companies:
        await Company.setup_invoicing_defaults(company)
        # Install path: matching the country MAY install the pack, since installing
        # modules is already what is happening right now.
        await Configuration.adopt_country_localization(company, allow_install=True)

    # Post selected demo invoices/bills to create journal entries
    from fullfinity.engine.middleware import get_param

    try:
        demo = await get_param("demo")
    except Exception:
        return
    if demo != "true":
        return

    FinancialDocument = get_model("FinancialDocument")

    # Post a subset of demo documents (rest stay as Draft for workflow variety)
    demo_documents = [
        # Customer Invoices
        "demo_invoice_pinnacle_001",
        "demo_invoice_northwind_001",
        "demo_invoice_aurora_001",
        "demo_invoice_tanaka_001",
        # Vendor Bills
        "demo_bill_ironbark_001",
        "demo_bill_nexgen_001",
        "demo_bill_shenzhen_001",
    ]
    for identifier in demo_documents:
        doc = await FinancialDocument.filter(identifier=identifier).first()
        if doc and doc.state == "Draft":
            await doc.post()

    # The returned Shenzhen enclosures: a debit note names the bill it corrects as its
    # Source, which only exists once that bill is posted — so it is set and posted here.
    shenzhen_bill = await FinancialDocument.filter(identifier="demo_bill_shenzhen_001").first()
    shenzhen_note = await FinancialDocument.filter(identifier="demo_debit_note_shenzhen_001").first()
    if shenzhen_bill and shenzhen_note and shenzhen_bill.state == "Posted" and shenzhen_note.state == "Draft":
        await shenzhen_note.update(source_document=shenzhen_bill.number)
        await shenzhen_note.post()

    # Aurora has paid part of its invoice — recorded through Record Payment, as a
    # bookkeeper does — so the receivables show a balance that is neither open nor settled.
    aurora = await FinancialDocument.filter(identifier="demo_invoice_aurora_001").first()
    if aurora and aurora.state == "Posted" and aurora.payment_status == "Unpaid" and aurora.total_due > 10000:
        wizard = await get_model("RecordPaymentWizard").new(
            {}, True, ctx={"default_financial_document": aurora.id}
        )
        # A first instalment, in the invoice's own currency (the dialog opens in it).
        wizard.amount = 10000.0
        await wizard.action_confirm()


async def post_update():
    """Companies that adopted a localization before tax return periods existed get their
    country's usual period (once; see Configuration.suggest_return_periods_for_adopters).

    Every company's Key Accounts are brought up to the role catalogue: a role shipped
    since the company was set up (production variance) is bound to its chart account
    now, rather than resolving by account type until someone opens Key Accounts.
    Idempotent — a mapping that exists, the customer's own choice included, is kept."""
    await get_model("Configuration").suggest_return_periods_for_adopters()
    AccountRole = get_model("AccountRole")
    for company_id in await get_model("Company").filter().values_list("id", flat=True).all():
        await AccountRole.materialize_mappings(company_id)
