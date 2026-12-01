# SPDX-License-Identifier: Apache-2.0
"""The shared contract of an EU pack's cross-border VAT, checked against its SHIPPED data.

Not a test module itself (no `test_` prefix): each EU localization subclasses it with its
own identifiers, so every pack is held to the same behaviour by one implementation —
adopting the pack gives the company its rules; a customer is routed by country, VAT
number and whether the line sells goods or services; the extension step reaches companies
that adopted the pack before it shipped them, once.
"""

from fullfinity.engine.base import get_model, elevate
from fullfinity.engine.testing import TestCase


class CrossBorderPackCase(TestCase):
    PACK = None              # "l10n_de"
    HOME = None              # alpha-3 of the pack's own country, "DEU"
    EU_NEIGHBOUR = "AUT"     # another EU country
    OUTSIDE = "USA"
    SALE_TAX = None          # the pack's standard sale tax
    PURCHASE_TAX = None      # the pack's standard purchase tax
    EXPECT = {}              # {(where, has_vat_number, side, supply): tax identifier or None}
    RULES = ()               # template identifiers of the shipped rules
    MARKER = None            # the pack's extension marker

    async def setUp(self):
        await super().setUp()
        if self.PACK is None:
            self.skipTest("abstract")
        Country = get_model("Country")
        self.module = await get_model("Module").filter(identifier=self.PACK).first()
        self.countries = {
            code: await Country.filter(code=code).first() for code in (self.HOME, self.EU_NEIGHBOUR, self.OUTSIDE)
        }
        currency = await get_model("Currency").filter(name="EUR").include_archived().first()
        self.company = (await get_model("Company").create(
            name=f"{self.PACK} cross-border", currency=currency.id, country=self.countries[self.HOME].id,
        ))[0]
        with elevate():
            await get_model("Configuration").adopt_localization(self.module, self.company.id)

    async def _rules(self, company_id=None):
        return await get_model("TaxRule").filter(company=company_id or self.company.id).include_archived().all()

    async def _variant(self, supply_type, side):
        Tax = get_model("Tax")
        sale = await Tax.filter(identifier=self.SALE_TAX).first()
        purchase = await Tax.filter(identifier=self.PURCHASE_TAX).first()
        product = (await get_model("Product").create(
            name=f"{supply_type} item",
            supply_type=supply_type,
            sale_taxes=[["link", sale.id]],
            purchase_taxes=[["link", purchase.id]],
        ))[0]
        return await get_model("ProductVariant").filter(product=product.id).first()

    async def _applied(self, where, has_vat_number, side, supply):
        TaxRule = get_model("TaxRule")
        country = self.countries[{"home": self.HOME, "eu": self.EU_NEIGHBOUR, "outside": self.OUTSIDE}[where]]
        contact = (await get_model("Contact").create(
            name=f"{where} contact", country=country.id,
            tax_number="XX123456789" if has_vat_number else None,
        ))[0]
        rule = await TaxRule.get_tax_rule(contact, self.company)
        taxes = await TaxRule.line_taxes(await self._variant(supply, side), side, rule)
        return [tax.identifier for tax in taxes]

    async def test_adopting_the_pack_gives_the_company_its_rules(self):
        identifiers = sorted(rule.identifier for rule in await self._rules())
        self.assertEqual(identifiers, sorted(f"{r}_c{self.company.id}" for r in self.RULES))

    async def test_adopting_again_creates_nothing(self):
        with elevate():
            await get_model("Configuration").adopt_localization(self.module, self.company.id)
        self.assertEqual(len(await self._rules()), len(self.RULES))

    async def test_each_customer_and_supplier_is_charged_what_the_law_says(self):
        wrong = []
        for (where, vat, side, supply), expected in self.EXPECT.items():
            applied = await self._applied(where, vat, side, supply)
            want = [expected] if expected else []
            if applied != want:
                wrong.append(f"{where}/{'VAT' if vat else 'no VAT'}/{side}/{supply}: {applied} != {want}")
        self.assertEqual(wrong, [])

    async def test_a_company_that_adopted_earlier_gets_the_rules_once(self):
        Configuration = get_model("Configuration")
        with elevate():
            for rule in await self._rules():
                await rule.delete()
        marker = f"{self.MARKER}_test_{self.company.id}"
        await Configuration.extend_adopted_localization(self.PACK, marker)
        self.assertEqual(len(await self._rules()), len(self.RULES))

        with elevate():
            for rule in await self._rules():
                await rule.delete()
        await Configuration.extend_adopted_localization(self.PACK, marker)
        self.assertEqual(await self._rules(), [], "a rule the company deleted came back")

    async def test_the_legal_reason_is_shipped_with_every_zero_rate(self):
        Tax = get_model("Tax")
        missing = []
        for identifier in {v for v in self.EXPECT.values() if v}:
            tax = await Tax.filter(identifier=identifier).first()
            if tax.applies_on == "Sale" and not tax.rate and not tax.exemption_reason:
                missing.append(identifier)
        self.assertEqual(missing, [])
