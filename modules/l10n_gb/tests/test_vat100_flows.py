# SPDX-License-Identifier: Apache-2.0
"""UK: every kind of supply a business posts lands in the VAT100 boxes HMRC names for it.

A London company adopts the pack and posts, through real invoices and bills, each case HMRC's
notices give a box rule for (VAT Notices 700/12, 703, 725, 735, 741A, the construction reverse
charge guide, postponed VAT accounting):

- a domestic sale (Boxes 1, 6); an export of goods and services supplied abroad (Box 6) — both
  picked by the shipped rule;
- a domestic reverse-charge sale: the supplier reports the value only (Box 6);
- a domestic purchase (Boxes 4, 7);
- imported goods under postponed accounting (Boxes 1, 4, 7) and with VAT paid at the border
  (Boxes 4, 7 — the VAT is owed to Border Force, not on the return);
- imported services, reverse-charged (Boxes 1, 4, 6, 7);
- a domestic reverse-charge purchase (Boxes 1, 4, 7 — never Box 6);
- Northern Ireland goods to and from the EU (Boxes 6 and 8; Boxes 2, 4, 7 and 9).

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_gb
"""

import uuid
from datetime import date, timedelta

from fullfinity.engine.base import as_company, elevate, get_model
from fullfinity.engine.testing import TestCase


class UkVat100FlowsTest(TestCase):
    async def setUp(self):
        await super().setUp()
        Country = get_model("Country")
        self.uk = await Country.filter(code="GBR").first()
        self.usa = await Country.filter(code="USA").first()
        self.france = await Country.filter(code="FRA").first()
        self.gbp = await get_model("Currency").filter(name="GBP").include_archived().first()
        self.company = (await get_model("Company").create(
            name=f"London Trading Ltd {uuid.uuid4().hex[:4]}", currency=self.gbp.id, country=self.uk.id,
            tax_number="GB123456789",
        ))[0]
        module = await get_model("Module").filter(identifier="l10n_gb").first()
        with elevate():
            await get_model("Configuration").adopt_localization(module, self.company.id)
        self.taxes = {t.identifier: t for t in await get_model("Tax").filter(identifier__startswith="uk_").all()}

    async def _variant(self, supply, sale="uk_vat_20", purchase="uk_input_vat_20"):
        product = (await get_model("Product").create(
            name=f"Item {uuid.uuid4().hex[:4]}", supply_type=supply,
            sale_taxes=[["link", [self.taxes[sale].id]]],
            purchase_taxes=[["link", [self.taxes[purchase].id]]],
        ))[0]
        return await get_model("ProductVariant").filter(product=product.id).first()

    async def _contact(self, country, vat=None):
        return (await get_model("Contact").create(
            name="Partner", country=country.id, is_customer=True, is_vendor=True, tax_number=vat,
        ))[0]

    async def _post(self, contact, variant, amount, doc_type="Customer Invoice"):
        Document = get_model("FinancialDocument")
        kind = "Purchase" if doc_type == "Vendor Bill" else "Sale"
        journal = await get_model("Journal").resolve_default(self.company.id, kind)
        with as_company(self.company.id):
            document = (await Document.create(
                type=doc_type, contact=contact.id, company=self.company.id, journal=journal.id,
                currency=self.gbp.id, date=date.today(), due_date=date.today() + timedelta(days=30),
            ))[0]
            await document.update(lines=[["create", {
                "description": "Item", "quantity": 1.0, "unit_price": amount, "product": variant.id,
            }]])
            document = await Document.filter(id=document.id).first()
            await document.post()
        return await Document.filter(id=document.id).first()

    async def _boxes(self):
        wizard = await get_model("TaxReturnWizard").new({
            "date_from": date.today() - timedelta(days=1), "date_to": date.today() + timedelta(days=1),
            "company": self.company.id,
        })
        data = await wizard._get_report_data()
        return {box["code"]: box["value"] for box in data["statutory_boxes"]}

    async def test_each_supply_lands_in_hmrcs_boxes(self):
        home = await self._contact(self.uk, vat="GB987654321")
        usa = await self._contact(self.usa)
        france = await self._contact(self.france, vat="FR40303265045")
        goods, services = await self._variant("Goods"), await self._variant("Services")

        await self._post(home, goods, 1000.40)                                          # 1, 6
        await self._post(usa, goods, 500.0)                                             # 6: export
        await self._post(usa, services, 300.0)                                          # 6: outside scope
        await self._post(home, await self._variant("Services", sale="uk_vat_rc_domestic_20"), 400.0)  # 6 only
        await self._post(home, goods, 600.0, "Vendor Bill")                             # 4, 7
        await self._post(usa, goods, 250.0, "Vendor Bill")                              # 1, 4, 7: postponed
        await self._post(usa, services, 100.0, "Vendor Bill")                           # 1, 4, 6, 7
        await self._post(home, await self._variant("Services", purchase="uk_input_vat_rc_domestic_20"),
                         200.0, "Vendor Bill")                                          # 1, 4, 7
        await self._post(usa, await self._variant("Goods", purchase="uk_input_vat_import_border_20"),
                         150.0, "Vendor Bill")                                          # 4, 7
        await self._post(france, await self._variant("Goods", sale="uk_vat_ni_eu_dispatch"), 700.0)   # 6, 8
        await self._post(france, await self._variant("Goods", purchase="uk_input_vat_ni_eu_20"),
                         300.0, "Vendor Bill")                                          # 2, 4, 7, 9

        self.assertEqual({code: round(value, 2) for code, value in (await self._boxes()).items()}, {
            "1": 310.08,    # 200.08 + 50 postponed + 20 imported services + 40 domestic reverse charge
            "2": 60.0,      # Northern Ireland acquisition from the EU
            "3": 370.08,
            "4": 320.0,     # 120 + 50 + 20 + 40 + 30 at the border + 60 acquisition
            "5": 50.08,
            "6": 3000.0,    # 1000.40 + 500 + 300 + 400 + 100 + 700, pence dropped
            "7": 1600.0,    # 600 + 250 + 100 + 200 + 150 + 300
            "8": 700.0,
            "9": 300.0,
        })

    async def test_box_5_is_never_negative(self):
        home = await self._contact(self.uk)
        await self._post(home, await self._variant("Goods"), 100.0, "Vendor Bill")
        boxes = await self._boxes()
        self.assertEqual((boxes["3"], boxes["4"], boxes["5"]), (0.0, 20.0, 20.0))
