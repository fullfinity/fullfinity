# SPDX-License-Identifier: Apache-2.0
# Init file for the Portugal Localization module
from fullfinity.engine.base import get_model


async def post_update():
    """Bring a database that adopted this pack before it shipped its cross-border IVA up to
    date: companies that already adopted it get the new taxes and their tax rules, once.
    Runs after the data is loaded — the new taxes and rule template exist only from then
    on, which is why this is not a ledger migration (replayed before the import)."""
    await get_model("Configuration").extend_adopted_localization(
        "l10n_pt", "l10n_pt_eu_cross_border_adopted"
    )
