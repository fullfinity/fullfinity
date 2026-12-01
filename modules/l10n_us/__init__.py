# SPDX-License-Identifier: Apache-2.0
# Init file for the US Localization module
from fullfinity.engine.base import logger, get_model


async def post_install():
    """
    Set up default configuration values for US companies.
    This runs after the module is installed.
    """
    Account = get_model("Account")
    Journal = get_model("Journal")

    # Get default accounts by identifier
    accounts_receivable = await Account.filter(identifier="accounts_receivable").first()
    accounts_payable = await Account.filter(identifier="accounts_payable").first()

    # Adoption is the CALLER's job, not this hook's. Whoever installs a localization for a
    # company adopts it for that company immediately after: the settings form
    # (`_handle_fiscal_localization_change`) and the country match at invoicing install
    # (`Configuration.adopt_country_localization`) both adopt it. This hook
    # also runs on a bare Apps install, where no company has selected this pack at all — so
    # adopting here would have to pick a company arbitrarily. It used to do exactly that for
    # a single-company DB, with `scope_records=False` to avoid stranding a company added
    # later; both the flag and that guard are gone now that every company owns the base
    # chart (`Account.adopt_base_chart`).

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


    logger.info("US Localization defaults have been configured")


async def post_update():
    """Take back the flat 7.5% sales and purchase taxes the pack used to ship, once.

    They were never right: there is no national sales tax, and sales tax paid on a purchase is
    not recoverable — yet the purchase tax was booked against the tax payable, reducing the
    liability by tax nobody can reclaim. For a tax still exactly as shipped (7.5%), companies
    stop defaulting to it and products stop carrying it, so nothing new is charged with it. The
    tax itself stays: documents, orders and subscriptions already issued with it still read as
    they were. A tax whose rate someone changed is theirs now and is left alone.
    """
    from fullfinity.engine.base import elevate
    from fullfinity.engine.middleware import get_param, set_param

    marker = "l10n_us_no_flat_sales_tax"
    if await get_param(marker) == "true":
        return
    Tax = get_model("Tax")
    CompanyConfig = get_model("CompanyConfig")
    with elevate():
        shipped = await Tax.filter(identifier__in=["us_sales_tax", "us_purchase_tax"], rate=7.5).all()
        ids = [tax.id for tax in shipped]
        if ids:
            for company in await get_model("Company").filter().all():
                for key in ("default_sale_tax", "default_purchase_tax"):
                    value = await CompanyConfig.get_value(key, company.id)
                    if value is not None and int(value) in ids:
                        await CompanyConfig.delete_value(key, company.id)
            await get_model("FkProductSaleTax").filter(tax__in=ids).delete()
            await get_model("FkProductPurchaseTax").filter(tax__in=ids).delete()
            logger.info("US localization: withdrew the flat 7.5% sales and purchase taxes")
    await set_param(marker, "true")
