# SPDX-License-Identifier: Apache-2.0
"""This pack ships its country's invoicing regime.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_ca -k test_invoice_regime
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestInvoiceRegime(TestCase):
    async def test_the_regime_is_seeded_for_the_country(self):
        regime = await get_model("InvoiceRegime").filter(identifier="ca_invoice_regime").first()
        self.assertIsNotNone(regime, "the pack's invoicing regime is not seeded")
        await regime.fetch_related("country")
        self.assertEqual(regime.country.identifier, "country_ca")
        self.assertEqual(regime.tax_id_label, "GST/HST No.")
