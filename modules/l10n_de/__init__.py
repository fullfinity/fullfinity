# SPDX-License-Identifier: Apache-2.0
# Init file for the Germany Localization module
from fullfinity.engine.base import *


async def post_install():
    """
    Set up default configuration values for German companies.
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


    # A fresh install already has the DATEV charts and the full UStVA: nothing to upgrade.
    from fullfinity.engine.middleware import set_param

    await set_param("l10n_de_datev_charts_ustva_2026", "true")
    await set_param(_ALL_BOXES_MARKER, "true")
    logger.info("Germany Localization defaults have been configured")


# The UStVA's net figure (Kz 83), as each earlier release shipped it. Shipped boxes reload from
# the data file on update, so this only backstops a database whose data has not been reloaded.
_PREVIOUS_KZ83 = "B81s + B86s + B89s + B93s + B47 + B85 - B66 - B61 - B67"
_KZ83 = "BZ48 - B39"

# The self-assessed taxes used to post to the plain 19 %/7 % VAT accounts. DATEV keeps them on
# their own automatic accounts (intra-community acquisition, § 13b): {tax: (old, new)} for the
# recoverable side (the distribution line), then for the owed side (`self_assessed_account`).
_REPOINTED_TAX_ACCOUNTS = {
    "de_input_ig_erwerb_19": (("vat_input_19", "de_vat_input_ig_19"), ("vat_payable_19", "de_vat_payable_ig_19")),
    "de_input_ig_erwerb_7": (("vat_input_7", "de_vat_input_ig_7"), ("vat_payable_7", "de_vat_payable_ig_7")),
    "de_input_13b_eu_19": (("vat_input_19", "de_vat_input_13b_19"), ("vat_payable_19", "de_vat_payable_13b_19")),
    "de_input_13b_eu_7": (("vat_input_7", "de_vat_input_13b_7"), ("vat_payable_7", "de_vat_payable_13b_7")),
    "de_input_13b_drittland_19": (("vat_input_19", "de_vat_input_13b_19"), ("vat_payable_19", "de_vat_payable_13b_19")),
    "de_input_13b_drittland_7": (("vat_input_7", "de_vat_input_13b_7"), ("vat_payable_7", "de_vat_payable_13b_7")),
}


async def post_update():
    """Bring a database that adopted this pack before it shipped its cross-border VAT up to
    date. Runs after the data is loaded — the new taxes, boxes and rule template exist only
    from then on, which is why this is not a ledger migration (replayed before the import).

    - Companies that already adopted the pack get the new taxes and their tax rules (once
      per addition: the cross-border VAT, then the small-business exemption).
    - The shipped 0% taxes get their treatment, legal reason and VATEX code where they
      still have none.
    - Then, once: DATEV's full SKR 03 / SKR 04 and the complete UStVA 2026
      (`_adopt_datev_charts_and_full_ustva`).
    """
    Configuration = get_model("Configuration")
    await get_model("Tax").apply_shipped_treatments("l10n_de")
    await get_model("TaxReportBox").update_shipped_formula("de_box_83", _PREVIOUS_KZ83, _KZ83)
    await Configuration.extend_adopted_localization("l10n_de", "l10n_de_eu_cross_border_adopted")
    # The small-business exemption tax (§ 19 UStG) reaches companies that adopted earlier.
    await Configuration.extend_adopted_localization("l10n_de", "l10n_de_small_business_adopted")
    await _adopt_datev_charts_and_full_ustva()
    await _adopt_every_ustva_box()


_ALL_BOXES_MARKER = "l10n_de_ustva_every_box"
# Accounts the charts gained with it, which a company that adopted its chart earlier lacks.
_ADDED_CHART_ACCOUNTS = ("de_vat_input_23a",)


async def _adopt_every_ustva_box():
    """Once per database: the pack now ships a tax for every Kennzahl of the UStVA — the
    16 %/5 % rates of 2020 (Kz 35/36, 95/98), the flat-rate farmers of § 24 (Kz 76/80, 77),
    the vehicle supplier of § 2a (Kz 49, 59) and the flat-rate input tax of § 23a (Kz 63).

    - Every company that adopted the pack gets those taxes, and the account § 23a posts to
      (SKR 03 1587 / SKR 04 1484) under its chart's number.
    - The tax for a new vehicle sold to a buyer without a VAT number (Kz 44) was shipped as a
      supply to a VAT-registered business, so posting it asked for the VAT number the buyer
      by definition does not have. It is an exemption — where it still reads as shipped.
    """
    from fullfinity.engine.middleware import get_param, set_param

    if await get_param(_ALL_BOXES_MARKER) == "true":
        return
    module = await get_model("Module").filter(identifier="l10n_de").first()
    if module is None:
        return
    Fk = get_model("FkAccountCompany")
    CompanyConfig = get_model("CompanyConfig")
    with elevate():
        accounts = await get_model("Account").filter(identifier__in=list(_ADDED_CHART_ACCOUNTS)).include_archived().all()
        for company in await get_model("Company").filter().all():
            adopted = await CompanyConfig.get_value("fiscal_localization", company.id)
            if not adopted or int(adopted) != module.id:
                continue
            chart = await get_model("AccountChart").for_company(module, company.id)
            if chart is None:
                continue
            entries = {entry["identifier"]: entry for entry in await chart.entries() if entry.get("identifier")}
            with as_company(company.id):
                for account in accounts:
                    entry = entries.get(account.identifier)
                    if entry is None or await Fk.filter(account__id=account.id, company__id=company.id).first():
                        continue
                    await Fk.create(account=account.id, company=company.id, code=str(entry["code"]), name=entry["name"])
        vehicle = await get_model("Tax").filter(identifier="de_mwst_ig_neufahrzeug").include_archived().first()
        if vehicle is not None and vehicle.vat_category == "Intra-Community Supply" and vehicle.exemption_reason_code == "VATEX-EU-IC":
            await vehicle.update(vat_category="Exempt", exemption_reason_code=None)
    await get_model("Configuration").extend_adopted_localization("l10n_de", "l10n_de_every_ustva_box_taxes_adopted")
    await set_param(_ALL_BOXES_MARKER, "true")


async def _adopt_datev_charts_and_full_ustva():
    """Once per database: the pack now ships DATEV's complete SKR 03 and SKR 04 and every
    Kennzahl of the UStVA 2026.

    - Every company that adopted the pack is renumbered onto SKR 03 — the chart it already
      kept, until it chooses SKR 04 — and gets the rest of the chart. A code or name the
      company edited (it no longer reads as `_previous_chart` shipped it) is kept.
    - Every shipped tax reports into the boxes `data/taxes.yaml` now names (the 0 % rate into
      Kz 87, the small-business exemption into Kz 48, ...).
    - The self-assessed taxes post to DATEV's own automatic accounts, where they still post
      to the plain VAT accounts.
    - The companies get the taxes added with it (exempt supplies, § 13b as supplier and as
      recipient, import VAT, the § 17 reductions, the return's correction lines).
    """
    from fullfinity.engine.middleware import get_param, set_param

    from ._previous_chart import PREVIOUS_CHART

    marker = "l10n_de_datev_charts_ustva_2026"
    if await get_param(marker) == "true":
        return
    module = await get_model("Module").filter(identifier="l10n_de").first()
    if module is None:
        return
    Account = get_model("Account")
    Fk = get_model("FkAccountCompany")
    CompanyConfig = get_model("CompanyConfig")
    await get_model("Tax").apply_shipped_boxes("l10n_de")
    with elevate():
        await _repoint_self_assessed_taxes()
        previous = {
            account.id: PREVIOUS_CHART[account.identifier]
            for account in await Account.filter(identifier__in=list(PREVIOUS_CHART)).all()
        }
        for company in await get_model("Company").filter().all():
            adopted = await CompanyConfig.get_value("fiscal_localization", company.id)
            if not adopted or int(adopted) != module.id:
                continue
            with as_company(company.id):
                edited = {
                    row.account_id: (row.code, row.name)
                    for row in await Fk.filter(account__id__in=list(previous), company__id=company.id).all()
                    if (row.code, row.name) != previous[row.account_id] and (row.code or row.name)
                }
            await Account.apply_localization_chart(module, company.id)
            with as_company(company.id):
                for row in await Fk.filter(account__id__in=list(edited), company__id=company.id).all():
                    code, name = edited[row.account_id]
                    await row.update(code=code, name=name)
    await get_model("Configuration").extend_adopted_localization("l10n_de", "l10n_de_ustva_2026_taxes_adopted")
    await set_param(marker, "true")


async def _repoint_self_assessed_taxes():
    """Move the self-assessed taxes onto DATEV's automatic accounts — only where a tax still
    posts where this pack used to send it; an account somebody chose stays."""
    Account = get_model("Account")
    Tax = get_model("Tax")
    Distribution = get_model("TaxDistribution")
    names = {name for pair in _REPOINTED_TAX_ACCOUNTS.values() for side in pair for name in side}
    accounts = {account.identifier: account for account in await Account.filter(identifier__in=list(names)).all()}
    for identifier, ((old_in, new_in), (old_owed, new_owed)) in _REPOINTED_TAX_ACCOUNTS.items():
        tax = await Tax.filter(identifier=identifier).include_archived().first()
        if tax is None or new_in not in accounts or new_owed not in accounts:
            continue
        if old_owed in accounts and tax.self_assessed_account_id == accounts[old_owed].id:
            await tax.update(self_assessed_account=accounts[new_owed].id)
        if old_in not in accounts:
            continue
        for line in await Distribution.filter(tax=tax.id).all():
            vals = {}
            if line.account_id == accounts[old_in].id:
                vals["account"] = accounts[new_in].id
            if line.refund_account_id == accounts[old_in].id:
                vals["refund_account"] = accounts[new_in].id
            if vals:
                await line.update(**vals)
