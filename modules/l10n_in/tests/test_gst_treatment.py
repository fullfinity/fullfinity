# SPDX-License-Identifier: Apache-2.0
"""How GST treats a contact — read by GSTR-1 (B2B, B2C, export, SEZ) and GSTR-3B Table 3.2.

Worked out from the GSTIN and the country, and kept when somebody declares what the GSTIN
cannot say (a composition dealer, an SEZ unit, a UN body).

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_in -k test_gst_treatment
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class GstTreatmentTest(TestCase):
    async def setUp(self):
        await super().setUp()
        Country = get_model("Country")
        self.india = await Country.filter(code="IND").first()
        self.usa = await Country.filter(code="USA").first()

    async def _contact(self, **vals):
        Contact = get_model("Contact")
        contact = (await Contact.create(name="Party", **vals))[0]
        return await Contact.filter(id=contact.id).first()

    async def test_the_treatment_follows_the_gstin_and_the_country(self):
        registered = await self._contact(country=self.india.id, tax_number="27AAPFU0939F1ZV")
        business = await self._contact(country=self.india.id)
        consumer = await self._contact(country=self.india.id, entity_type="Person")
        abroad = await self._contact(country=self.usa.id, tax_number="12-3456789")
        self.assertEqual(
            [c.gst_treatment for c in (registered, business, consumer, abroad)],
            ["Registered Business", "Unregistered Business", "Consumer", "Overseas"],
        )

    async def test_a_declared_treatment_stays_while_the_gstin_does(self):
        dealer = await self._contact(country=self.india.id, tax_number="29AAACC1206D1ZM")
        await dealer.update(gst_treatment="Composition Dealer")
        await dealer.update(name="Dealer & Sons")
        await dealer.update(tax_number="29AAACC1206D2ZL")
        dealer = await get_model("Contact").filter(id=dealer.id).first()
        self.assertEqual(dealer.gst_treatment, "Composition Dealer")

        await dealer.update(tax_number=None)
        dealer = await get_model("Contact").filter(id=dealer.id).first()
        self.assertEqual(dealer.gst_treatment, "Unregistered Business")

    async def test_a_person_under_a_company_takes_the_companys_treatment(self):
        company = await self._contact(country=self.india.id, tax_number="27AAPFU0939F1ZV")
        person = await self._contact(country=self.india.id, entity_type="Person", parent=company.id)
        self.assertEqual(await person.gst_commercial_treatment(), "Registered Business")
