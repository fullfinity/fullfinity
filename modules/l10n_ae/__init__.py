# SPDX-License-Identifier: Apache-2.0
# Init file for the UAE Localization module
from fullfinity.engine.base import logger, get_model

# The emirates, keyed by the ISO 3166-2 code the states are generated with — the code each
# VAT201 Box 1 part reports — with the names the FTA's return uses (the generated ones are
# transliterations: "Dubayy", "Ash Shāriqah").
EMIRATES = {
    "AE-AZ": "Abu Dhabi", "AE-DU": "Dubai", "AE-SH": "Sharjah", "AE-AJ": "Ajman",
    "AE-UQ": "Umm Al Quwain", "AE-RK": "Ras Al Khaimah", "AE-FU": "Fujairah",
}


async def name_emirates():
    """Give every emirate the name the FTA uses, where it still carries the generated one.
    Idempotent; a name someone edited is kept."""
    import pycountry

    generated = {sub.code: sub.name for sub in pycountry.subdivisions.get(country_code="AE")}
    for state in await get_model("CountryState").filter(code__in=list(EMIRATES)).all():
        if state.name == generated.get(state.code):
            await state.update(name=EMIRATES[state.code])


async def post_install():
    """
    Set up default configuration values for UAE companies.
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


    await name_emirates()

    # A fresh install seeds the regime with Arabic already; mark it done so a later update
    # never re-sets a language the company has since cleared.
    from fullfinity.engine.middleware import set_param

    await set_param(_ARABIC_LABELS_MARKER, "true")
    await set_param(_ARTICLES_59_60_MARKER, "true")
    logger.info("UAE Localization defaults have been configured")


_ARABIC_LABELS_MARKER = "l10n_ae_regime_arabic_labels"


async def post_update():
    """Bring a database that adopted this pack before invoices carried Arabic labels up to
    date: the invoicing regime prints them beside English (once — the regime is
    `apply_once`, so its seed never reaches an existing database, and a company that clears
    the language afterwards keeps its choice)."""
    from fullfinity.engine.base import elevate
    from fullfinity.engine.middleware import get_param, set_param

    with elevate():
        await name_emirates()
        # Box 14 was the only total while the return had Boxes 1, 9 and their VAT; it is now
        # Box 12 (due) less Box 13 (recoverable), which add reverse charge and imports.
        await get_model("TaxReportBox").update_shipped_formula("ae_box_14", "B1V - B9V", "B12 - B13")
        await _articles_59_60()
    # Reverse charge and imports reach a company that adopted the pack before them: the
    # taxes, and the rule that picks them for a supplier abroad.
    await get_model("Configuration").extend_adopted_localization("l10n_ae", "l10n_ae_vat201_reverse_charge_adopted")

    if await get_param(_ARABIC_LABELS_MARKER) == "true":
        return
    with elevate():
        regime = await get_model("InvoiceRegime").filter(identifier="ae_invoice_regime").first()
        arabic = await get_model("Language").filter(identifier="ar").include_archived().first()
        if regime is not None and arabic is not None and not regime.second_language_id:
            await regime.update(second_language=arabic.id)
    await set_param(_ARABIC_LABELS_MARKER, "true")


_ARTICLES_59_60_MARKER = "l10n_ae_regime_articles_59_60"


async def _articles_59_60():
    """Bring the regime of a database that adopted the pack before these were shipped up to
    the Executive Regulation: Art. 59(1)(h)-(k), each line's amount payable, the gross amount
    and the tax expressed in AED (on an invoice in another currency, too); Art. 60(1)(e)-(g),
    a credit note states the value it corrects and why. Once, so a company that turns either
    off keeps its choice."""
    from fullfinity.engine.middleware import get_param, set_param

    if await get_param(_ARTICLES_59_60_MARKER) == "true":
        return
    regime = await get_model("InvoiceRegime").filter(identifier="ae_invoice_regime").first()
    if regime is not None:
        await regime.update(company_currency_amounts="Every Amount", credit_note_states_correction=True)
    await set_param(_ARTICLES_59_60_MARKER, "true")
