# SPDX-License-Identifier: Apache-2.0
# Init file for the New Zealand Localization module
from fullfinity.engine.base import logger, get_model


async def post_install():
    """Give the shipped journals their default accounts from this pack's chart.

    Adoption is the CALLER's job, not this hook's: the settings form
    (`_handle_fiscal_localization_change`) and the country match at invoicing install or
    company creation (`Configuration.adopt_country_localization`) adopt the pack for the
    company that chose it. This hook also runs on a bare Apps install, where no company has
    selected the pack, so it must not pick one.
    """
    Account = get_model("Account")
    Journal = get_model("Journal")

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
            logger.info(f"Set default account on {journal.name} journal to {account.name}")

    logger.info("New Zealand Localization defaults have been configured")


async def post_update():
    """Bring a database that adopted the pack before it shipped the reverse charge on imported
    services up to it, once: the shipped taxes report into the boxes the pack now names (Box 5
    takes the reverse-charged services), and companies that adopted the pack get the two
    reverse-charge taxes."""
    from fullfinity.engine.middleware import get_param, set_param

    marker = "l10n_nz_reverse_charge_imported_services"
    if await get_param(marker) == "true":
        return
    await get_model("Tax").apply_shipped_boxes("l10n_nz")
    await get_model("TaxReportBox").update_shipped_formula("nz_box_5", "BTS + BSG + B6", "BTS + BSG + B6 + BRS + BRG")
    await get_model("Configuration").extend_adopted_localization("l10n_nz", "l10n_nz_reverse_charge_adopted")
    await set_param(marker, "true")
