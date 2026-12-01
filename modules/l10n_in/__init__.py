# SPDX-License-Identifier: Apache-2.0
# Init file for the India Localization module
from fullfinity.engine.base import logger, get_model

# The GST state codes (CBIC) and the names Indian invoices use, keyed by the ISO 3166-2
# code the states are generated with. Every GSTIN opens with its state's code, and an
# invoice states its place of supply under it. 25 (Daman and Diu) merged into 26 in 2020;
# Andhra Pradesh has used 37 since 2014. The generated names carry ISO transliteration
# marks ("Karnātaka") no Indian document uses.
GST_STATES = {
    "IN-JK": ("01", "Jammu and Kashmir"), "IN-HP": ("02", "Himachal Pradesh"), "IN-PB": ("03", "Punjab"),
    "IN-CH": ("04", "Chandigarh"), "IN-UK": ("05", "Uttarakhand"), "IN-HR": ("06", "Haryana"),
    "IN-DL": ("07", "Delhi"), "IN-RJ": ("08", "Rajasthan"), "IN-UP": ("09", "Uttar Pradesh"),
    "IN-BR": ("10", "Bihar"), "IN-SK": ("11", "Sikkim"), "IN-AR": ("12", "Arunachal Pradesh"),
    "IN-NL": ("13", "Nagaland"), "IN-MN": ("14", "Manipur"), "IN-MZ": ("15", "Mizoram"),
    "IN-TR": ("16", "Tripura"), "IN-ML": ("17", "Meghalaya"), "IN-AS": ("18", "Assam"),
    "IN-WB": ("19", "West Bengal"), "IN-JH": ("20", "Jharkhand"), "IN-OD": ("21", "Odisha"),
    "IN-CG": ("22", "Chhattisgarh"), "IN-MP": ("23", "Madhya Pradesh"), "IN-GJ": ("24", "Gujarat"),
    "IN-DH": ("26", "Dadra and Nagar Haveli and Daman and Diu"), "IN-MH": ("27", "Maharashtra"),
    "IN-KA": ("29", "Karnataka"), "IN-GA": ("30", "Goa"), "IN-LD": ("31", "Lakshadweep"),
    "IN-KL": ("32", "Kerala"), "IN-TN": ("33", "Tamil Nadu"), "IN-PY": ("34", "Puducherry"),
    "IN-AN": ("35", "Andaman and Nicobar Islands"), "IN-TS": ("36", "Telangana"),
    "IN-AP": ("37", "Andhra Pradesh"), "IN-LA": ("38", "Ladakh"),
}


async def set_gst_state_codes():
    """Give every Indian state its GST code, where it has none, and its plain name, where it
    still carries the generated one. Idempotent; a name someone edited is kept."""
    import unicodedata

    def plain(text):
        return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))

    CountryState = get_model("CountryState")
    for state in await CountryState.filter(code__in=list(GST_STATES)).all():
        code, name = GST_STATES[state.code]
        vals = {}
        if not state.tax_code:
            vals["tax_code"] = code
        if state.name != name and plain(state.name or "") != (state.name or ""):
            vals["name"] = name
        if vals:
            await state.update(**vals)


async def post_install():
    """
    Set up default configuration values for Indian companies.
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


    await set_gst_state_codes()
    logger.info("India Localization defaults have been configured")


async def post_update():
    """Bring a database that adopted this pack before GST 2.0 and place of supply up to date.
    Runs after the data is loaded — the new taxes, boxes and rule template exist only from
    then on.

    - Every state gets its GST code.
    - The invoicing regime states the place of supply and whether reverse charge applies
      (once: a company that switches them off afterwards keeps its choice).
    - Net tax payable counts the tax owed under reverse charge, where it was never edited.
    - Companies that already adopted the pack get the new taxes and the state rules (once).
    """
    from fullfinity.engine.base import elevate
    from fullfinity.engine.middleware import get_param, set_param

    await set_gst_state_codes()
    marker = "l10n_in_regime_place_of_supply"
    if await get_param(marker) != "true":
        with elevate():
            regime = await get_model("InvoiceRegime").filter(identifier="in_invoice_regime").first()
            if regime is not None:
                await regime.update(
                    show_place_of_supply=True, show_reverse_charge=True,
                    foreign_place_of_supply=regime.foreign_place_of_supply or "96-Other Country",
                )
        await set_param(marker, "true")
    await get_model("Configuration").extend_adopted_localization("l10n_in", "l10n_in_gst_place_of_supply_adopted")
    await _gstr3b_by_table()
    await _rcm_supplies_in_31a()


async def _rcm_supplies_in_31a():
    """Report the value of supplies taxed under reverse charge with the outward taxable
    supplies (GSTR-3B Table 3.1(a), no tax), once — where GSTN's own mapping puts GSTR-1
    Table 4B. They were left off the return before."""
    from fullfinity.engine.middleware import get_param, set_param

    marker = "l10n_in_rcm_supplies_in_31a"
    if await get_param(marker) == "true":
        return
    await get_model("Tax").apply_shipped_boxes("l10n_in")
    await set_param(marker, "true")


_GSTR3B_MARKER = "l10n_in_gstr3b_by_table"


async def _gstr3b_by_table():
    """Bring a database that adopted the pack before GSTR-3B was laid out by table and tax
    head up to it, once:
    - every shipped tax, and each CGST/SGST component, reports into the boxes the pack now
      names (domestic reverse charge's credit moves to 4(A)(3));
    - companies that adopted the pack get the taxes added with it (imports of goods and
      services, exports with payment, non-GST and exempt supplies, ITC reversals);
    - their "Exports and Imports" rule sends imported goods to IGST paid at customs and
      imported services to the import-of-services reverse charge — only where a mapping still
      says what the pack shipped before, so a company's own edit stands."""
    from fullfinity.engine.base import elevate
    from fullfinity.engine.middleware import get_param, set_param
    from fullfinity.engine.Q import Q

    if await get_param(_GSTR3B_MARKER) == "true":
        return
    await get_model("Tax").apply_shipped_boxes("l10n_in")
    await get_model("Configuration").extend_adopted_localization("l10n_in", "l10n_in_gstr3b_taxes_adopted")
    Tax = get_model("Tax")
    Mapping = get_model("TaxRuleTaxMapping")
    with elevate():
        for rate in ("5", "12", "18", "28", "40"):
            goods = await Tax.filter(identifier=f"india_input_igst_import_goods_{rate}").first()
            services = await Tax.filter(identifier=f"india_input_igst_import_services_{rate}").first()
            old_rcm = await Tax.filter(identifier=f"india_input_rcm_igst_{rate}").first()
            sources = await Tax.filter(identifier__in=[f"india_input_gst_{rate}", f"india_input_igst_{rate}"]).all()
            source_ids = [tax.id for tax in sources]
            if not (goods and services and old_rcm and source_ids):
                continue
            overseas = Q(tax_rule__identifier__startswith="in_tax_rule_overseas_c") & Q(tax_src__in=source_ids)
            await Mapping.filter(overseas & Q(applies_to="Goods") & Q(tax_dest__isnull=True)).update(tax_dest=goods.id)
            await Mapping.filter(overseas & Q(applies_to="Services") & Q(tax_dest=old_rcm.id)).update(tax_dest=services.id)
    await set_param(_GSTR3B_MARKER, "true")
