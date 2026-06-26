from fullfinity.engine.base import *
import pycountry


async def post_install():
    """Set up default accounts and post demo data."""
    env = env_ctx.get()
    Company = get_model("Company")
    Journal = get_model("Journal")
    Account = get_model("Account")
    CompanyConfig = get_model("CompanyConfig")

    # Get current user's company, fall back to first company in DB
    company = None
    if env.default_company_id:
        company = await Company.filter(id=env.default_company_id).first()
    if not company:
        company = await Company.filter().order_by("id ASC").first()
    if not company:
        return

    # Assign company to journals without one
    journals_without_company = await Journal.filter(company__isnull=True).all()
    for journal in journals_without_company:
        journal.company = company
        await journal.save()

    # Set CompanyConfig defaults from the minimal chart of accounts
    # (l10n modules override these with locale-specific accounts later)
    account_defaults = {
        "default_income_account": "revenue_product_sales",
        "default_expense_account": "cost_of_goods_sold",
        "exchange_gain_account": "currency_exchange_gain",
        "exchange_loss_account": "currency_exchange_loss",
    }
    for config_key, account_identifier in account_defaults.items():
        account = await Account.filter(identifier=account_identifier).first()
        if account:
            existing = await CompanyConfig.get_value(config_key)
            if not existing:
                await CompanyConfig.set_value(config_key, account.id)

    # Set up Bank/Cash journal payment accounts (AR/AP)
    accounts_receivable = await Account.filter(identifier="accounts_receivable").first()
    accounts_payable = await Account.filter(identifier="accounts_payable").first()
    if accounts_receivable and accounts_payable:
        bank_cash_journals = await Journal.filter(type__in=["Bank", "Cash"]).all()
        for journal in bank_cash_journals:
            updates = {}
            if not journal.payment_debit_account:
                updates["payment_debit_account"] = accounts_receivable
            if not journal.payment_credit_account:
                updates["payment_credit_account"] = accounts_payable
            if updates:
                await journal.update(**updates)

    # Auto-install matching l10n module based on company's country
    await _auto_install_localization(company)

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


async def _auto_install_localization(company):
    """Auto-install the l10n module matching the company's country."""
    Module = get_model("Module")
    CompanyConfig = get_model("CompanyConfig")

    await company.fetch_related("country")
    if not company.country or not company.country.code:
        return

    # Country.code stores alpha_3 (e.g., "USA", "GBR"); l10n folders use alpha_2 (e.g., "l10n_us")
    country_alpha3 = company.country.code
    py_country = pycountry.countries.get(alpha_3=country_alpha3)
    if not py_country:
        return

    folder_suffix = f"l10n_{py_country.alpha_2.lower()}"
    l10n_module = await Module.filter(path__endswith=folder_suffix).first()
    if not l10n_module:
        return

    with elevate():
        if l10n_module.state != "Installed":
            logger.info(f"Auto-installing localization module: {l10n_module.name}")
            await l10n_module.immediate_install()

        # Store as the company's fiscal localization
        await CompanyConfig.set_value("fiscal_localization", l10n_module.id, company.id)
