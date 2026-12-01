# SPDX-License-Identifier: Apache-2.0
"""
Tax rule auto-apply through the FORM path.

`TaxRule.get_tax_rule` is covered directly elsewhere. What was never covered is the
path a user actually takes: pick a customer on a new quotation / invoice and expect
the tax rule to land in the field. That runs through `new()` + `trigger_ui_effects`,
and the value only reaches the browser if the effect reports the field as changed.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestTaxRuleUiEffect(TestCase):
    async def _fixtures(self, name):
        Country = get_model("Country")
        Contact = get_model("Contact")
        TaxRule = get_model("TaxRule")
        Company = get_model("Company")

        company = await Company.filter().order_by("id ASC").first()
        country = await Country.filter().order_by("id ASC").first()
        if not country or not company:
            self.skipTest("no country/company data")

        rule = await TaxRule.create(
            name=f"Auto {name}",
            company=company.id,
            auto_apply=True,
            country=country.id,
        )
        contact = await Contact.create(name=f"Customer {name}", country=country.id)
        return company, contact, rule

    async def test_sale_order_form_applies_tax_rule(self):
        company, contact, rule = await self._fixtures("SO")
        SaleOrder = get_model("SaleOrder")

        order = await SaleOrder.new({"company": company.id, "contact": contact.id}, False)
        order, changed = await order.trigger_ui_effects("contact")

        self.assertEqual(order.tax_rule_id, rule.id, "tax rule not resolved on the sale form")
        self.assertIn("tax_rule", changed, "tax rule resolved but never reported to the browser")

    async def test_sale_order_form_applies_tax_rule_without_company_in_vals(self):
        """A single-company install never sends `company` — the widget is group-gated out
        of the form — so the effect must still resolve the rule."""
        company, contact, rule = await self._fixtures("SO-nocompany")
        SaleOrder = get_model("SaleOrder")

        order = await SaleOrder.new({"contact": contact.id}, False)
        order, changed = await order.trigger_ui_effects("contact")

        self.assertEqual(order.tax_rule_id, rule.id, "tax rule not resolved without company in vals")
        self.assertIn("tax_rule", changed)

    async def test_invoice_form_applies_tax_rule(self):
        company, contact, rule = await self._fixtures("INV")
        FinancialDocument = get_model("FinancialDocument")

        doc = await FinancialDocument.new(
            {"company": company.id, "type": "Customer Invoice", "contact": contact.id}, False
        )
        doc, changed = await doc.trigger_ui_effects("contact")

        self.assertEqual(doc.tax_rule_id, rule.id, "tax rule not resolved on the invoice form")
        self.assertIn("tax_rule", changed, "tax rule resolved but never reported to the browser")
