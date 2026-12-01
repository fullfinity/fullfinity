# SPDX-License-Identifier: Apache-2.0
# Init file for the France Localization module
from fullfinity.engine.base import logger, get_model


async def post_install():
    """
    Set up default configuration values for French companies.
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


    logger.info("France Localization defaults have been configured")


async def post_update():
    """Bring a database that adopted this pack before it shipped its cross-border VAT up to
    date. Runs after the data is loaded — the new taxes, boxes and rule template exist only
    from then on, which is why this is not a ledger migration (replayed before the import).

    - Companies that already adopted the pack get the new taxes and their tax rules (once).
    - The shipped 0% tax gets its treatment and legal reason where it still has none.
    - The CA3 gross TVA (line 16) gains the autoliquidated TVA, where it was never edited.
    """
    Configuration = get_model("Configuration")
    await get_model("Tax").apply_shipped_treatments("l10n_fr")
    await get_model("TaxReportBox").update_shipped_formula(
        "fr_box_16", "BT20 + BT10 + BT55 + BT21", "BT20 + BT10 + BT55 + BT21 + BTAIC + BTAS",
    )
    await Configuration.extend_adopted_localization("l10n_fr", "l10n_fr_eu_cross_border_adopted")
