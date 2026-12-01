# SPDX-License-Identifier: Apache-2.0
# Init file for the Kuwait Localization module
from fullfinity.engine.base import logger, get_model


async def post_install():
    """Give the Sale, Purchase, Bank and Cash journals their default accounts from the chart.

    Adoption is the CALLER's job, not this hook's: whoever installs a localization for a
    company adopts it for that company right after (the settings form, the country match at
    invoicing install — `Configuration.adopt_country_localization` — and the install of the
    pack itself through `Company.adopt_installed_modules`). This hook also runs on a bare Apps
    install, where no company has chosen the pack, so it adopts nothing.
    """
    Account = get_model("Account")
    journal_account_map = {
        "Sale": await Account.filter(identifier="accounts_receivable").first(),
        "Purchase": await Account.filter(identifier="accounts_payable").first(),
        "Bank": await Account.filter(identifier="checking_account").first(),
        "Cash": await Account.filter(identifier="petty_cash").first(),
    }
    for journal in await get_model("Journal").filter(type__in=list(journal_account_map)).all():
        account = journal_account_map.get(journal.type)
        if account and not journal.default_account_id:
            await journal.update(default_account=account)
    logger.info("Kuwait Localization defaults have been configured")
