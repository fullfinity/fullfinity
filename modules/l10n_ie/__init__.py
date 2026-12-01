# SPDX-License-Identifier: Apache-2.0
# Init file for the Ireland Localization module
from fullfinity.engine.base import elevate, get_model, logger


async def post_install():
    """
    Set up default configuration values for Irish companies.
    This runs after the module is installed.
    """
    Account = get_model("Account")
    Journal = get_model("Journal")

    # Adoption is the CALLER's job, not this hook's. Whoever installs a localization for a
    # company adopts it for that company immediately after: the settings form
    # (`_handle_fiscal_localization_change`) and the country match at invoicing install
    # (`Configuration.adopt_country_localization`, which finds this pack as `l10n_ie` from the
    # company's country) both adopt it. This hook also runs on a bare Apps install, where no
    # company has selected this pack at all — so it adopts nothing.
    journal_account_map = {
        "Sale": await Account.filter(identifier="accounts_receivable").first(),
        "Purchase": await Account.filter(identifier="accounts_payable").first(),
        "Bank": await Account.filter(identifier="checking_account").first(),
        "Cash": await Account.filter(identifier="petty_cash").first(),
    }
    for journal in await Journal.filter(type__in=list(journal_account_map.keys())).all():
        account = journal_account_map.get(journal.type)
        if account and not journal.default_account:
            await journal.update(default_account=account)
            logger.info("Set default account on %s journal to %s", journal.name, account.name)

    logger.info("Ireland Localization defaults have been configured")


async def post_update():
    """Bring a database that installed the pack before its invoices stated their totals in euro
    up to it, once. The regime is seeded once (`apply_once`), so a changed data file never
    reaches it on its own. Only a regime still at the old shipped "Tax" moves to "Totals": one
    somebody set to anything else keeps their choice. (The VAT3 boxes need nothing here — they
    reload from their data file on every update.)"""
    from fullfinity.engine.middleware import get_param, set_param

    marker = "l10n_ie_invoice_totals_in_euro"
    if await get_param(marker) == "true":
        return
    with elevate():
        regime = await get_model("InvoiceRegime").filter(identifier="ie_invoice_regime").first()
        if regime is not None and regime.company_currency_amounts == "Tax":
            await regime.update(company_currency_amounts="Totals")
    await set_param(marker, "true")
