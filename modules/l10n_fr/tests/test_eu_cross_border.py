# SPDX-License-Identifier: Apache-2.0
"""France's cross-border TVA, from the shipped taxes and rules.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_fr -k test_eu_cross_border
"""

from fullfinity.engine.base import get_model
from fullfinity.modules.invoicing.tests import cross_border_pack_case as case


class TestFrenchCrossBorderVat(case.CrossBorderPackCase):
    PACK = "l10n_fr"
    HOME = "FRA"
    SALE_TAX = "fr_tva_20"
    PURCHASE_TAX = "fr_input_tva_20"
    MARKER = "l10n_fr_eu_cross_border_adopted"
    RULES = ("fr_tax_rule_domestic", "fr_tax_rule_eu_business",
             "fr_tax_rule_third_country_business", "fr_tax_rule_third_country")
    EXPECT = {
        ("home", True, "Sale", "Goods"): "fr_tva_20",
        ("home", True, "Purchase", "Services"): "fr_input_tva_20",
        ("eu", True, "Sale", "Goods"): "fr_tva_lic",
        ("eu", True, "Sale", "Services"): "fr_tva_psi",
        ("eu", True, "Purchase", "Goods"): "fr_input_aic_20",
        ("eu", True, "Purchase", "Services"): "fr_input_autoliq_20",
        ("eu", False, "Sale", "Goods"): "fr_tva_20",
        ("outside", True, "Sale", "Goods"): "fr_tva_export",
        ("outside", True, "Sale", "Services"): "fr_tva_hors_champ",
        ("outside", True, "Purchase", "Goods"): None,
        ("outside", True, "Purchase", "Services"): "fr_input_autoliq_20",
        ("outside", False, "Sale", "Goods"): "fr_tva_export",
        ("outside", False, "Sale", "Services"): "fr_tva_20",
    }

    async def test_autoliquidated_tva_is_due_and_deductible(self):
        Tax = get_model("Tax")
        for identifier, owed in (("fr_input_aic_20", "TAIC"), ("fr_input_autoliq_20", "TAS")):
            tax = await Tax.filter(identifier=identifier).prefetch_related("tax_box", "self_assessed_box").first()
            self.assertEqual((tax.tax_box.code, tax.self_assessed_box.code), ("20", owed), identifier)
        gross = await get_model("TaxReportBox").filter(identifier="fr_box_16").first()
        self.assertIn("BTAIC", gross.formula)
        self.assertIn("BTAS", gross.formula)

    async def test_a_franchise_invoice_states_article_293_b(self):
        tax = await get_model("Tax").filter(identifier="fr_tva_0").first()
        self.assertEqual(tax.vat_category, "Exempt")
        self.assertIn("293 B", tax.exemption_reason)
