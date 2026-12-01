# SPDX-License-Identifier: Apache-2.0
"""This pack ships its country's invoicing regime and classifies its exempt taxes.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_gb -k test_invoice_regime
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.modules.l10n_gb.migrations import ship_tax_treatments


class TestInvoiceRegime(TestCase):
    async def test_the_regime_is_seeded_for_the_country(self):
        regime = await get_model("InvoiceRegime").filter(identifier="gb_invoice_regime").first()
        self.assertIsNotNone(regime, "the pack's invoicing regime is not seeded")
        await regime.fetch_related("country")
        self.assertEqual(regime.country.identifier, "country_gb")
        self.assertEqual(regime.tax_id_label, "VAT Reg. No.")

    async def test_shipped_tax_treatment_reaches_an_existing_database(self):
        """`data` fixture: a database seeded before the treatment shipped gets it; one a user
        classified by hand keeps theirs."""
        Tax = get_model("Tax")
        tax = await Tax.filter(identifier="uk_vat_exempt").first()
        self.assertEqual(tax.vat_category, "Exempt", "a fresh install loads the treatment from data")
        await tax.update(vat_category="Standard Rate", exemption_reason=None)

        await ship_tax_treatments(self.env)

        tax = await Tax.filter(identifier="uk_vat_exempt").first()
        self.assertEqual(tax.vat_category, "Exempt")
        self.assertTrue(tax.exemption_reason)

        await tax.update(vat_category="Outside Scope", exemption_reason="Our own wording")
        await ship_tax_treatments(self.env)
        tax = await Tax.filter(identifier="uk_vat_exempt").first()
        self.assertEqual((tax.vat_category, tax.exemption_reason), ("Outside Scope", "Our own wording"))
