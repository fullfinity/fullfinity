# SPDX-License-Identifier: Apache-2.0
"""Ireland's cross-border VAT, from the shipped taxes and rules — the shared EU pack contract.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_ie -k test_eu_cross_border
"""

from fullfinity.engine.base import get_model
from fullfinity.modules.invoicing.tests import cross_border_pack_case as case


class TestIrishCrossBorderVat(case.CrossBorderPackCase):
    PACK = "l10n_ie"
    HOME = "IRL"
    SALE_TAX = "ie_vat_23"
    PURCHASE_TAX = "ie_input_23"
    MARKER = "l10n_ie_eu_cross_border_adopted"
    RULES = ("ie_tax_rule_domestic", "ie_tax_rule_eu_business",
             "ie_tax_rule_third_country_business", "ie_tax_rule_third_country")
    EXPECT = {
        ("home", True, "Sale", "Goods"): "ie_vat_23",
        ("home", True, "Purchase", "Services"): "ie_input_23",
        ("eu", True, "Sale", "Goods"): "ie_vat_ic_goods",
        ("eu", True, "Sale", "Services"): "ie_vat_eu_services",
        ("eu", True, "Purchase", "Goods"): "ie_input_ic_goods_23",
        ("eu", True, "Purchase", "Services"): "ie_input_eu_services_23",
        ("eu", False, "Sale", "Goods"): "ie_vat_23",
        ("eu", False, "Sale", "Services"): "ie_vat_23",
        ("outside", True, "Sale", "Goods"): "ie_vat_export",
        ("outside", True, "Sale", "Services"): "ie_vat_services_outside_eu",
        ("outside", True, "Purchase", "Goods"): None,
        ("outside", True, "Purchase", "Services"): "ie_input_non_eu_services_23",
        ("outside", False, "Sale", "Goods"): "ie_vat_export",
        ("outside", False, "Sale", "Services"): "ie_vat_23",
        ("outside", False, "Purchase", "Services"): "ie_input_non_eu_services_23",
    }

    async def test_the_self_assessed_taxes_report_owed_at_t1_and_reclaimed_at_t2(self):
        Tax = get_model("Tax")
        expected = {
            "ie_input_ic_goods_23": "E2R23",
            "ie_input_eu_services_23": "ES2R23",
            "ie_input_pa_23": "PA1R23",
            "ie_input_non_eu_services_23": "P1",
        }
        for identifier, value_box in expected.items():
            tax = await Tax.filter(identifier=identifier).prefetch_related(
                "tax_box", "self_assessed_box", "self_assessed_base_box"
            ).first()
            self.assertTrue(tax.self_assessed, identifier)
            self.assertEqual(
                (tax.tax_box.code, tax.self_assessed_box.code, tax.self_assessed_base_box.code),
                ("T2", "T1", value_box), identifier,
            )

    async def test_the_ec_sales_list_reads_the_eu_supplies(self):
        """The VIES return takes what the EC Sales List reads: the intra-Community supply of goods
        and the reverse-charged services, by their treatment."""
        Tax = get_model("Tax")
        goods = await Tax.filter(identifier="ie_vat_ic_goods").first()
        services = await Tax.filter(identifier="ie_vat_eu_services").first()
        self.assertEqual((goods.vat_category, services.vat_category), ("Intra-Community Supply", "Reverse Charge"))
