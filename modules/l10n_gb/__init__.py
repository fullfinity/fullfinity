# Init file for the United Kingdom Localization module
from fullfinity.engine.base import env_ctx, logger, get_model


async def post_install():
    """
    Set up default configuration values for UK companies.
    This runs after the module is installed.
    """
    env = env_ctx.get()
    CompanyConfig = get_model("CompanyConfig")
    Account = get_model("Account")
    PaymentTerm = get_model("PaymentTerm")
    Tax = get_model("Tax")
    Journal = get_model("Journal")

    # Get default accounts by identifier
    income_account = await Account.filter(identifier="revenue_product_sales").first()
    expense_account = await Account.filter(identifier="cost_of_goods_sold").first()
    exchange_gain_account = await Account.filter(identifier="currency_exchange_gain").first()
    exchange_loss_account = await Account.filter(identifier="currency_exchange_loss").first()
    accounts_receivable = await Account.filter(identifier="accounts_receivable").first()
    accounts_payable = await Account.filter(identifier="accounts_payable").first()
    downpayment_account = await Account.filter(identifier="customer_down_payments").first()
    payment_term_30 = await PaymentTerm.filter(identifier="payment_term_30_days").first()
    # Use VAT 20% as the standard rate in UK
    sale_tax = await Tax.filter(identifier="uk_vat_20").first()
    purchase_tax = await Tax.filter(identifier="uk_input_vat_20").first()

    # Set global defaults (company=None) - companies can override
    if income_account:
        await CompanyConfig.set_value("default_income_account", income_account.id)
        logger.info(f"Set default income account to: {income_account.name}")

    if expense_account:
        await CompanyConfig.set_value("default_expense_account", expense_account.id)
        logger.info(f"Set default expense account to: {expense_account.name}")

    if exchange_gain_account:
        await CompanyConfig.set_value("exchange_gain_account", exchange_gain_account.id)
        logger.info(f"Set exchange gain account to: {exchange_gain_account.name}")

    if exchange_loss_account:
        await CompanyConfig.set_value("exchange_loss_account", exchange_loss_account.id)
        logger.info(f"Set exchange loss account to: {exchange_loss_account.name}")

    if payment_term_30:
        await CompanyConfig.set_value("default_customer_payment_terms", payment_term_30.id)
        await CompanyConfig.set_value("default_vendor_payment_terms", payment_term_30.id)
        logger.info(f"Set default payment terms to: {payment_term_30.name}")

    if sale_tax:
        await CompanyConfig.set_value("default_sale_tax", sale_tax.id)
        logger.info(f"Set default sale tax to: {sale_tax.name}")

    if purchase_tax:
        await CompanyConfig.set_value("default_purchase_tax", purchase_tax.id)
        logger.info(f"Set default purchase tax to: {purchase_tax.name}")

    if downpayment_account:
        await CompanyConfig.set_value("default_downpayment_account", downpayment_account.id)

    # Record this module as the fiscal localization so the VAT100 Tax Return resolves
    # regardless of install path (Apps or Settings). Global default — companies can
    # override per-company in Settings; the Settings flow also sets it per company.
    Module = get_model("Module")
    gb_module = await Module.filter(identifier="l10n_gb").first()
    if gb_module:
        await CompanyConfig.set_value("fiscal_localization", gb_module.id)
        logger.info("Set fiscal localization to UK (l10n_gb)")

    # Set up default accounts on journals
    checking_account = await Account.filter(identifier="checking_account").first()
    petty_cash = await Account.filter(identifier="petty_cash").first()

    journal_account_map = {
        "Sale": accounts_receivable,
        "Purchase": accounts_payable,
        "Bank": checking_account,
        "Cash": petty_cash,
    }
    all_journals = await Journal.filter(type__in=list(journal_account_map.keys())).all()
    for journal in all_journals:
        account = journal_account_map.get(journal.type)
        if account and not journal.default_account:
            await journal.update(default_account=account)
            logger.info(f"Set default account on {journal.name} journal to {account.name}")

    # Set up Bank/Cash journal payment accounts (AR/AP)
    if accounts_receivable and accounts_payable:
        bank_cash_journals = [j for j in all_journals if j.type in ("Bank", "Cash")]
        for journal in bank_cash_journals:
            updates = {}
            if not journal.payment_debit_account:
                updates["payment_debit_account"] = accounts_receivable
            if not journal.payment_credit_account:
                updates["payment_credit_account"] = accounts_payable
            if updates:
                await journal.update(**updates)
                logger.info(f"Set payment accounts on {journal.name} journal")

    logger.info("UK Localization defaults have been configured")
