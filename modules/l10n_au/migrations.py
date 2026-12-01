# SPDX-License-Identifier: Apache-2.0
"""Data migrations for this localization pack, replayed once per database by `-u all`."""


async def ship_tax_treatments(env):
    """Classify this pack's zero-rated and exempt taxes on a database that already had them.

    The treatment now lives in `data/taxes.yaml`, but the taxes are seeded once, so an existing
    database keeps them on "Standard Rate" — and its invoices would state no exemption. Applied
    from that same file by `Tax.apply_shipped_treatments`, which leaves a hand-set one alone.
    """
    from fullfinity.engine.base import get_model

    await get_model("Tax").apply_shipped_treatments("l10n_au")
