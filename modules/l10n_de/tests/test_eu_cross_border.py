# SPDX-License-Identifier: Apache-2.0
"""Germany's cross-border VAT, from the shipped taxes and rules.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_de -k test_eu_cross_border
"""

from fullfinity.engine.base import get_model
from fullfinity.modules.invoicing.tests import cross_border_pack_case as case


class TestGermanCrossBorderVat(case.CrossBorderPackCase):
    PACK = "l10n_de"
    HOME = "DEU"
    SALE_TAX = "de_mwst_19"
    PURCHASE_TAX = "de_input_mwst_19"
    MARKER = "l10n_de_eu_cross_border_adopted"
    RULES = ("de_tax_rule_domestic", "de_tax_rule_eu_business",
             "de_tax_rule_third_country_business", "de_tax_rule_third_country")
    EXPECT = {
        ("home", True, "Sale", "Goods"): "de_mwst_19",
        ("home", True, "Purchase", "Services"): "de_input_mwst_19",
        ("eu", True, "Sale", "Goods"): "de_mwst_ig_lieferung",
        ("eu", True, "Sale", "Services"): "de_mwst_eu_leistung",
        ("eu", True, "Purchase", "Goods"): "de_input_ig_erwerb_19",
        ("eu", True, "Purchase", "Services"): "de_input_13b_eu_19",
        ("eu", False, "Sale", "Goods"): "de_mwst_19",
        ("eu", False, "Sale", "Services"): "de_mwst_19",
        ("outside", True, "Sale", "Goods"): "de_mwst_ausfuhr",
        ("outside", True, "Sale", "Services"): "de_mwst_nicht_steuerbar",
        ("outside", True, "Purchase", "Goods"): None,
        ("outside", True, "Purchase", "Services"): "de_input_13b_drittland_19",
        ("outside", False, "Sale", "Goods"): "de_mwst_ausfuhr",
        ("outside", False, "Sale", "Services"): "de_mwst_19",
        ("outside", False, "Purchase", "Services"): "de_input_13b_drittland_19",
    }

    async def test_the_self_assessed_taxes_report_into_the_ustva_lines(self):
        Tax = get_model("Tax")
        expected = {
            "de_input_ig_erwerb_19": ("61", "89s", "89"),
            "de_input_ig_erwerb_7": ("61", "93s", "93"),
            "de_input_13b_eu_19": ("67", "47", "46"),
            "de_input_13b_drittland_19": ("67", "85", "84"),
        }
        for identifier, (recovered, owed, owed_base) in expected.items():
            tax = await Tax.filter(identifier=identifier).prefetch_related(
                "tax_box", "self_assessed_box", "self_assessed_base_box"
            ).first()
            self.assertTrue(tax.self_assessed, identifier)
            self.assertEqual(
                (tax.tax_box.code, tax.self_assessed_box.code, tax.self_assessed_base_box.code),
                (recovered, owed, owed_base), identifier,
            )

    async def test_the_net_figure_includes_the_tax_owed_and_recovered(self):
        """The tax owed adds up in line 37, the tax recovered comes off in line 45, and Kz 83
        is what remains of both."""
        Box = get_model("TaxReportBox")
        owed = await Box.filter(identifier="de_box_z37").first()
        for code in ("B89s", "B93s", "B47", "B85"):
            self.assertIn(code, owed.formula)
        remaining = await Box.filter(identifier="de_box_z45").first()
        for code in ("BZ37", "- B61", "- B67"):
            self.assertIn(code, remaining.formula)
        net = await Box.filter(identifier="de_box_83").first()
        self.assertEqual(net.formula, "BZ48 - B39")
