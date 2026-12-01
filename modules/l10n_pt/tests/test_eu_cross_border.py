# SPDX-License-Identifier: Apache-2.0
"""Portugal's cross-border IVA, from the shipped taxes and rules.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_pt -k test_eu_cross_border
"""

from fullfinity.engine.base import get_model
from fullfinity.modules.invoicing.tests import cross_border_pack_case as case


class TestPortugueseCrossBorderVat(case.CrossBorderPackCase):
    PACK = "l10n_pt"
    HOME = "PRT"
    SALE_TAX = "pt_iva_continente_normal_sale"
    PURCHASE_TAX = "pt_iva_continente_normal_purchase"
    MARKER = "l10n_pt_eu_cross_border_adopted"
    RULES = ("pt_tax_rule_domestic", "pt_tax_rule_eu_business",
             "pt_tax_rule_third_country_business", "pt_tax_rule_third_country")
    EXPECT = {
        ("home", True, "Sale", "Goods"): "pt_iva_continente_normal_sale",
        ("eu", True, "Sale", "Goods"): "pt_iva_isento_intracomunitario",
        ("eu", True, "Sale", "Services"): "pt_iva_autoliquidacao_servicos",
        ("eu", True, "Purchase", "Goods"): "pt_iva_continente_normal_aquisicao_intracomunitaria",
        ("eu", True, "Purchase", "Services"): "pt_iva_continente_normal_autoliquidacao",
        ("eu", False, "Sale", "Goods"): "pt_iva_continente_normal_sale",
        ("outside", True, "Sale", "Goods"): "pt_iva_isento_exportacao",
        ("outside", True, "Sale", "Services"): "pt_iva_nao_sujeito",
        ("outside", True, "Purchase", "Goods"): None,
        ("outside", False, "Sale", "Services"): "pt_iva_continente_normal_sale",
    }

    async def test_a_madeira_purchase_is_self_assessed_at_madeiras_rate(self):
        tax = await get_model("Tax").filter(identifier="pt_iva_madeira_normal_aquisicao_intracomunitaria").first()
        self.assertAlmostEqual(float(tax.rate), 22.0, places=2)
        self.assertTrue(tax.self_assessed)
