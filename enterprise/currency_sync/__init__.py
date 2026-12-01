# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Exchange rate sync — fetch once on install, so switching it on produces rates."""
from fullfinity.engine.base import *


async def _seed_rates(enable: bool):
    """Pull rates immediately rather than waiting for this instance's slot.

    The scheduled pass runs in one hour out of a six-hour window, chosen by hashing the database
    name so that instances do not all ask at once. Excellent for load, terrible for the person
    who has just switched the feature on: they would see an empty Currency Rates list for up to
    a day and reasonably conclude it was broken.

    Failure here is logged, never raised. An install must not be undone because a third party
    was briefly unreachable -- the hourly pass will fill them in, and `/health` on the service
    reports staleness meanwhile.
    """
    Integration = get_model("Integration")

    integration = await Integration.filter(identifier="currency_sync").first()
    if integration is None:
        # The catalog registration runs its own pass over integration modules; on a fresh
        # install this hook can land first. The scheduled sync picks it up.
        return

    # Enabled per company on FIRST install, because installing it IS the request. Left off, the
    # feature would be installed, visible, and doing nothing until someone found the switch.
    # Never on an update: by then "off" is a company's answer (one pricing by contract), and
    # an upgrade that switched it back on would file rates under it with nothing said.
    if enable:
        for company in await get_model("Company").filter(active=True).all():
            with as_company(company.id):
                live = await Integration.filter(identifier="currency_sync").first()
                if live is not None and not live.enabled:
                    await live.update(enabled=True)

    try:
        await Integration.sync_exchange_rates_now()
    except Exception as exc:
        logger.warning("Exchange rates could not be fetched during install (%s). The "
                           "scheduled sync will retry.", exc)


async def post_install():
    await _seed_rates(enable=True)


async def post_update():
    await _seed_rates(enable=False)
