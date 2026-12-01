# SPDX-License-Identifier: Apache-2.0
"""A sale line charges the product's taxes under the ORDER's tax rule — on every path.

The derivation lived in the line form's product effect alone, so a line created any other
way (the API, an import, a CRM opportunity, the shop) carried no taxes at all; a quote
template copied the product's taxes unmapped; and a customer change on an existing order
moved the order's rule while every line kept charging under the old one. One answer now —
`TaxRule.line_taxes` — and the line STORES it, so what it shows, prints and posts is what
it charges.
"""

import uuid

from fullfinity.engine.base import get_model, get_user_company
from fullfinity.engine.testing import TestCase


class LineTaxesTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        unique = uuid.uuid4().hex[:6]
        Tax = get_model("Tax")
        cls.company = await get_user_company(None)
        cls.standard = await Tax.create(name=f"Std 20 {unique}", rate=20.0, applies_on="Both")
        cls.zero = await Tax.create(name=f"Zero {unique}", rate=0.0, applies_on="Both")
        Account = get_model("Account")
        payable = await Account.create(
            name=f"Line Tax {unique}", code=f"2210-{unique}", type="Current Liability"
        )
        for tax in (cls.standard, cls.zero):
            await get_model("TaxDistribution").create(
                tax=tax.id, account=payable.id, refund_account=payable.id, percentage=100.0
            )
        cls.rule = await get_model("TaxRule").create(
            name=f"Zero Rating {unique}", company=cls.company.id
        )
        await get_model("TaxRuleTaxMapping").create(
            tax_rule=cls.rule.id, tax_src=cls.standard.id, tax_dest=cls.zero.id
        )
        Contact = get_model("Contact")
        cls.zero_rated = await Contact.create(
            name=f"Zero Rated {unique}", entity_type="Company", tax_rule=cls.rule.id
        )
        cls.domestic = await Contact.create(name=f"Domestic {unique}", entity_type="Company")
        product = await get_model("Product").create(
            name=f"Taxed Widget {unique}", sale_price=100.0, sale_allowed=True,
            track_inventory=False,
        )
        await product.update(sale_taxes=[["link", [cls.standard.id]]])
        cls.variant = await get_model("ProductVariant").filter(product=product.id).first()

    async def _order(self, contact):
        return (await get_model("SaleOrder").create(contact=contact.id))[0]

    async def _line(self, order, **extra):
        return (
            await get_model("SaleOrderLine").create(
                order=order.id, product_variant=self.variant.id, quantity=1,
                unit_price=100.0, **extra,
            )
        )[0]

    @staticmethod
    async def tax_ids(line):
        reread = await get_model("SaleOrderLine").filter(id=line.id).prefetch_related("taxes").first()
        return sorted(tax.id for tax in reread.taxes or [])


class TestEveryPathDerivesTheLineTaxes(LineTaxesTestBase):
    async def test_a_line_created_through_the_api_is_taxed(self):
        line = await self._line(await self._order(self.domestic))
        self.assertEqual(await self.tax_ids(line), [self.standard.id])

    async def test_it_is_taxed_under_the_customers_rule(self):
        line = await self._line(await self._order(self.zero_rated))
        self.assertEqual(await self.tax_ids(line), [self.zero.id])

    async def test_taxes_the_caller_gives_stand(self):
        line = await self._line(await self._order(self.zero_rated), taxes=[])
        self.assertEqual(await self.tax_ids(line), [])

    async def test_a_quote_from_a_template_maps_the_templates_taxes(self):
        Template = get_model("SaleQuoteTemplate")
        template = (await Template.create(name="Taxed Template", company=self.company.id))[0]
        await get_model("SaleQuoteTemplateLine").create(
            template=template.id, product_variant=self.variant.id, quantity=1,
            description="Taxed Widget",
            unit_price=100.0, taxes=[["link", [self.standard.id]]],
        )
        await Template.action_create_quote([template], contact=self.zero_rated.id)
        order = await get_model("SaleOrder").filter(contact=self.zero_rated.id).order_by("id DESC").first()
        await order.fetch_related("lines")
        self.assertEqual(await self.tax_ids(order.lines[0]), [self.zero.id])


class TestARuleChangeRetaxesTheLines(LineTaxesTestBase):
    async def test_a_new_customer_brings_their_rule_to_every_line(self):
        order = await self._order(self.domestic)
        line = await self._line(order)
        await order.update(contact=self.zero_rated.id)
        self.assertEqual(await self.tax_ids(line), [self.zero.id])
        reread = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertEqual(reread.total_tax, 0.0)
        await order.update(contact=self.domestic.id)
        self.assertEqual(await self.tax_ids(line), [self.standard.id])

    async def test_resaving_the_same_customer_keeps_a_hand_edit(self):
        order = await self._order(self.zero_rated)
        line = await self._line(order)
        await line.update(taxes=[["set", []]])
        await order.update(contact=self.zero_rated.id)
        self.assertEqual(await self.tax_ids(line), [])

    async def test_the_form_shows_the_new_rule_on_every_line(self):
        order = await self._order(self.domestic)
        await self._line(order)
        form = await get_model("SaleOrder").filter(id=order.id).first()
        form.tax_rule = self.rule
        await form.trigger_ui_effects("tax_rule")
        self.assertEqual([tax.id for tax in form.lines[0].taxes], [self.zero.id])
