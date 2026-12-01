# SPDX-License-Identifier: Apache-2.0
"""A pricelist's Country Groups limit which customers get it by default on a quote.

They used to be honoured only by the online store's pricelist selector: a quote for a
customer anywhere took the first pricelist by sequence, restricted or not.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestPricelistCountryGroups(TestCase):
    async def _setup(self):
        Pricelist = get_model("Pricelist")
        Country = get_model("Country")
        CountryGroup = get_model("CountryGroup")
        countries = await Country.filter().order_by("id ASC").limit(2).all()
        if len(countries) < 2:
            self.skipTest("needs two countries")
        home, abroad = countries
        group = await CountryGroup.create(name="Test Market")
        await group.update(countries=[["link", [home.id]]])
        # Ahead of every other pricelist, and restricted to one market.
        restricted = await Pricelist.create(name="Home Market Prices", sequence=-1000)
        await restricted.update(country_groups=[["link", [group.id]]])
        return restricted, home, abroad

    async def test_quote_default_honours_country_groups(self):
        Contact = get_model("Contact")
        SaleOrder = get_model("SaleOrder")
        restricted, home, abroad = await self._setup()

        local = await Contact.create(name="Local Buyer", is_customer=True, country=home.id)
        foreign = await Contact.create(name="Foreign Buyer", is_customer=True, country=abroad.id)
        unknown = await Contact.create(name="Countryless Buyer", is_customer=True)

        local_order = await SaleOrder.create(contact=local)
        foreign_order = await SaleOrder.create(contact=foreign)
        unknown_order = await SaleOrder.create(contact=unknown)

        self.assertEqual(local_order.pricelist_id, restricted.id)
        self.assertNotEqual(
            foreign_order.pricelist_id, restricted.id,
            "a customer outside the pricelist's country groups was given it by default",
        )
        self.assertNotEqual(unknown_order.pricelist_id, restricted.id)

    async def test_assigned_pricelist_still_applies(self):
        """The restriction governs the automatic default, not a deliberate assignment."""
        Contact = get_model("Contact")
        SaleOrder = get_model("SaleOrder")
        restricted, _home, abroad = await self._setup()
        foreign = await Contact.create(
            name="Assigned Buyer", is_customer=True, country=abroad.id, pricelist=restricted.id
        )
        order = await SaleOrder.create(contact=foreign)
        self.assertEqual(order.pricelist_id, restricted.id)
