# SPDX-License-Identifier: Apache-2.0
# Init file for the Singapore Localization module
from fullfinity.engine.base import logger, get_model


async def post_install():
    """
    Set up default configuration values for Singapore companies.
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


    logger.info("Singapore Localization defaults have been configured")


async def post_update():
    """Bring a database that adopted the pack before its GST F5 was laid out in full up to it,
    once: every shipped tax reports into the boxes the pack now names, carries its partial
    exemption class, and companies that adopted the pack get the IRAS tax codes added with it."""
    from fullfinity.engine.base import elevate
    from fullfinity.engine.middleware import get_param, set_param

    marker = "l10n_sg_gst_f5_by_iras_codes"
    if await get_param(marker) == "true":
        return
    await get_model("Tax").apply_shipped_boxes("l10n_sg")
    await _ship_partial_exemption_classes()
    await get_model("Configuration").extend_adopted_localization("l10n_sg", "l10n_sg_iras_codes_adopted")
    await set_param(marker, "true")


async def _ship_partial_exemption_classes():
    """The class each shipped tax has in data/taxes.yaml, where a tax still has none."""
    import os
    import yaml

    from fullfinity.engine.base import elevate

    path = os.path.join(os.path.dirname(__file__), "data", "taxes.yaml")
    with open(path) as fh:
        entries = yaml.safe_load(fh) or []
    Tax = get_model("Tax")
    with elevate():
        for entry in entries:
            if entry.get("data_type") != "Tax" or not entry.get("sg_partial_exemption_class"):
                continue
            tax = await Tax.filter(identifier=entry["identifier"]).include_archived().first()
            if tax is not None and not tax.sg_partial_exemption_class:
                await tax.update(sg_partial_exemption_class=entry["sg_partial_exemption_class"])
