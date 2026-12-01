# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


async def _seed_billing_journals():
    """Default each company's subscription billing journal to its Sale journal so
    the Setup form opens populated instead of blank. It's an explicit,
    inspectable default (not a silent runtime 'first journal of type X'), and it
    only fills a company that hasn't already chosen one — never overwrites."""
    Company = get_model("Company")
    Journal = get_model("Journal")
    CompanyConfig = get_model("CompanyConfig")

    for company in await Company.filter().all():
        if await CompanyConfig.get_value("subscription_journal", company.id):
            continue
        # The company's own Sale journal, else a shared one — never another company's.
        journal = await Journal.resolve_default(company.id, "Sale")
        if journal:
            await CompanyConfig.set_value("subscription_journal", journal.id, company.id)


async def post_install():
    await _seed_billing_journals()
    await _run_demo_billing()


async def _run_demo_billing():
    """Run the billing that is due on the demo subscriptions — the same nightly
    `cron_generate_invoices`, once per period Nova Tech owes. Both card customers' saved card
    has expired, so each renewal is invoiced and its collection fails into dunning: Oasis is
    Past Due after one attempt, Nova Tech suspended after the third."""
    from fullfinity.engine.middleware import get_param

    try:
        demo = await get_param("demo")
    except Exception:
        return
    if demo != "true":
        return
    Subscription = get_model("Subscription")
    for _period in range(3):
        await Subscription.cron_generate_invoices()


async def post_update():
    await _seed_billing_journals()
