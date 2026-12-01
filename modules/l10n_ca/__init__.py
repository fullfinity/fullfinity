# SPDX-License-Identifier: Apache-2.0
# Init file for the Canada Localization module
from fullfinity.engine.base import logger, get_model


async def post_install():
    """
    Set up default configuration values for Canadian companies.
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


    logger.info("Canada Localization defaults have been configured")


async def post_update():
    """Bring a database that adopted the pack before the full GST/HST and QST returns up to
    them, once: every tax reports into the lines the pack now names; companies that adopted it
    get the province rules and the taxes added with them (HST 14% for Nova Scotia, zero-rated,
    exempt, PST 6%, GST on imports); and PST paid on purchases goes to cost, since it is not
    recoverable — where its account is still the receivable it shipped with."""
    from fullfinity.engine.base import elevate
    from fullfinity.engine.middleware import get_param, set_param

    marker = "l10n_ca_gst34_qst_provinces"
    if await get_param(marker) == "true":
        return
    await get_model("Tax").apply_shipped_boxes("l10n_ca")
    await get_model("Configuration").extend_adopted_localization("l10n_ca", "l10n_ca_province_rules_adopted")
    Account = get_model("Account")
    receivable = await Account.filter(identifier="pst_receivable").first()
    cost = await Account.filter(identifier="pst_not_recoverable").first()
    if receivable is not None and cost is not None:
        with elevate():
            await get_model("TaxDistribution").filter(
                tax__identifier="ca_input_pst_7", account=receivable.id,
            ).update(account=cost.id, refund_account=cost.id)
    await set_param(marker, "true")
