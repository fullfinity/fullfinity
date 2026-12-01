# SPDX-License-Identifier: Apache-2.0
"""Data migrations for this localization pack, replayed once per database by `-u all`."""


async def ship_customs_value(env):
    """Levy this pack's import VAT on the customs value on a database that already had it.

    The flag ships in `data/taxes.yaml`, but the taxes are seeded once, so an existing database
    would keep levying import VAT on the supplier's price. Applied from that same file by
    `Tax.apply_shipped_treatments`.
    """
    from fullfinity.engine.base import get_model

    await get_model("Tax").apply_shipped_treatments("l10n_bh")
