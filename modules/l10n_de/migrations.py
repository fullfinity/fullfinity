# SPDX-License-Identifier: Apache-2.0
"""Data migrations for this localization pack, replayed once per database by `-u all`."""


async def ship_seller_details(env):
    """Ask this country's companies for the seller details its invoices must state.

    The regime's `show_legal_form`, … flags now ship in `data/invoice_regime.yaml`, but the
    regime is seeded once, so an existing database would keep them off and the company form
    would not ask for them. Applied from that same file by
    `InvoiceRegime.apply_shipped_seller_details`.
    """
    from fullfinity.engine.base import get_model

    await get_model("InvoiceRegime").apply_shipped_seller_details("l10n_de")
