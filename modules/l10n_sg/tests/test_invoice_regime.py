# SPDX-License-Identifier: Apache-2.0
"""This pack ships its country's invoicing regime and classifies its exempt taxes.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_sg -k test_invoice_regime
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.modules.l10n_sg.migrations import ship_tax_treatments


class TestInvoiceRegime(TestCase):
    async def test_the_regime_is_seeded_for_the_country(self):
        regime = await get_model("InvoiceRegime").filter(identifier="sg_invoice_regime").first()
        self.assertIsNotNone(regime, "the pack's invoicing regime is not seeded")
        await regime.fetch_related("country")
        self.assertEqual(regime.country.identifier, "country_sg")
        self.assertEqual(regime.tax_id_label, "GST Reg. No.")

    async def test_shipped_tax_treatment_reaches_an_existing_database(self):
        """`data` fixture: a database seeded before the treatment shipped gets it; one a user
        classified by hand keeps theirs."""
        Tax = get_model("Tax")
        tax = await Tax.filter(identifier="sg_gst_exempt").first()
        self.assertEqual(tax.vat_category, "Exempt", "a fresh install loads the treatment from data")
        await tax.update(vat_category="Standard Rate", exemption_reason=None)

        await ship_tax_treatments(self.env)

        tax = await Tax.filter(identifier="sg_gst_exempt").first()
        self.assertEqual(tax.vat_category, "Exempt")
        self.assertTrue(tax.exemption_reason)

        await tax.update(vat_category="Outside Scope", exemption_reason="Our own wording")
        await ship_tax_treatments(self.env)
        tax = await Tax.filter(identifier="sg_gst_exempt").first()
        self.assertEqual((tax.vat_category, tax.exemption_reason), ("Outside Scope", "Our own wording"))

    async def test_the_regime_states_the_totals_and_cites_the_invoice(self):
        """IRAS: a foreign-currency tax invoice restates the total before GST, the GST and the
        total with it in dollars; a credit note gives the original invoice's number and date."""
        regime = await get_model("InvoiceRegime").filter(identifier="sg_invoice_regime").first()
        self.assertEqual(
            (regime.company_currency_amounts, regime.credit_note_cites_invoice, regime.credit_note_states_reason),
            ("Totals", True, False),
        )

    async def test_shipped_invoice_rules_reach_an_existing_database(self):
        """`data` id=23 fixture (invoicing's `ship_invoice_rules`): a regime seeded before the
        totals and the credit-note rule shipped gets them; one somebody set to state nothing
        keeps that."""
        from fullfinity.modules.invoicing.migrations import ship_invoice_rules

        regime = await get_model("InvoiceRegime").filter(identifier="sg_invoice_regime").first()
        await regime.update(company_currency_amounts="Tax", credit_note_cites_invoice=False)
        await ship_invoice_rules(self.env)
        regime = await get_model("InvoiceRegime").filter(identifier="sg_invoice_regime").first()
        self.assertEqual((regime.company_currency_amounts, regime.credit_note_cites_invoice), ("Totals", True))

        await regime.update(company_currency_amounts="Not Stated")
        await ship_invoice_rules(self.env)
        regime = await get_model("InvoiceRegime").filter(identifier="sg_invoice_regime").first()
        self.assertEqual(regime.company_currency_amounts, "Not Stated")
