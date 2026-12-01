# SPDX-License-Identifier: Apache-2.0
"""This pack ships its country's invoicing regime.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_in -k test_invoice_regime
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestInvoiceRegime(TestCase):
    async def test_the_regime_is_seeded_for_the_country(self):
        regime = await get_model("InvoiceRegime").filter(identifier="in_invoice_regime").first()
        self.assertIsNotNone(regime, "the pack's invoicing regime is not seeded")
        await regime.fetch_related("country")
        self.assertEqual(regime.country.identifier, "country_in")
        self.assertEqual(regime.tax_id_label, "GSTIN")

    async def test_the_invoice_is_the_recipients_original_and_has_a_signatory(self):
        """CGST Rules rule 48 (copies marked "ORIGINAL FOR RECIPIENT") and rule 46(q) (the
        supplier's or authorised representative's signature)."""
        regime = await get_model("InvoiceRegime").filter(identifier="in_invoice_regime").first()
        self.assertEqual((regime.copy_label, regime.show_signatory), ("Original for Recipient", True))

    async def test_an_existing_database_gets_the_copy_marking_and_signatory(self):
        """`data` id=26 fixture (invoicing's `ship_copy_marking_and_signatory`): a regime seeded
        before these shipped gets them; one already given its own marking keeps it."""
        from fullfinity.modules.invoicing.migrations import ship_copy_marking_and_signatory

        Regime = get_model("InvoiceRegime")
        regime = await Regime.filter(identifier="in_invoice_regime").first()
        await regime.update(copy_label=None, show_signatory=False)
        await ship_copy_marking_and_signatory(self.env)
        regime = await Regime.filter(identifier="in_invoice_regime").first()
        self.assertEqual((regime.copy_label, regime.show_signatory), ("Original for Recipient", True))

        await regime.update(copy_label="Duplicate for Supplier")
        await ship_copy_marking_and_signatory(self.env)
        regime = await Regime.filter(identifier="in_invoice_regime").first()
        self.assertEqual(regime.copy_label, "Duplicate for Supplier")
