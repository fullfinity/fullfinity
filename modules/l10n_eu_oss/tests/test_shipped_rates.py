# SPDX-License-Identifier: Apache-2.0
"""The shipped EU rate table is complete and coherent.

A gap here does not raise — a category with no row falls back to the standard rate, a tier a
country lacks leaves a product with no rate until someone sells one — so every country, every
category and every tier a category names is checked against the installed data. A handful of
long-standing rates are pinned as an independent check on the table itself.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_eu_oss -k test_shipped_rates
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.l10n_eu_oss.models.eu_vat_rate import EU_VAT_CATEGORIES


class ShippedRatesTest(TestCase):
    async def setUp(self):
        await super().setUp()
        eu = await get_model("CountryGroup").filter(identifier="country_group_eu").prefetch_related("countries").first()
        self.eu = {country.iso_alpha_2(): country for country in eu.countries}
        self.rates = await get_model("EuVatRate").filter().prefetch_related("country").all()
        self.categories = await get_model("EuVatCategoryRate").filter().prefetch_related("country").all()

    async def test_all_27_member_states_have_a_standard_rate(self):
        self.assertEqual(len(self.eu), 27)
        with_standard = {r.country.iso_alpha_2() for r in self.rates if r.tier == "Standard"}
        self.assertEqual(sorted(set(self.eu) - with_standard), [])

    async def test_every_country_classifies_every_category(self):
        have = {(c.country.iso_alpha_2(), c.category) for c in self.categories}
        missing = sorted(f"{cc}/{category}" for cc in self.eu for category in EU_VAT_CATEGORIES if (cc, category) not in have)
        self.assertEqual(missing, [])

    async def test_every_category_names_a_tier_its_country_has(self):
        EuVatRate = get_model("EuVatRate")
        broken = sorted([
            f"{c.country.iso_alpha_2()}/{c.category} -> {c.tier}"
            for c in self.categories if await EuVatRate.rate_in_force(c.country_id, c.tier) is None
        ])
        self.assertEqual(broken, [])

    async def test_rates_are_plausible(self):
        odd = sorted(f"{r.name}" for r in self.rates if not 0 <= r.rate <= 30 or (r.tier == "Zero") != (r.rate == 0))
        self.assertEqual(odd, [])

    async def test_long_standing_rates(self):
        EuVatRate = get_model("EuVatRate")

        async def in_force(cc, tier):
            row = await EuVatRate.rate_in_force(self.eu[cc].id, tier)
            return row.rate if row else None

        self.assertEqual(await in_force("DE", "Standard"), 19.0)
        self.assertEqual(await in_force("FR", "Standard"), 20.0)
        self.assertEqual(await in_force("HU", "Standard"), 27.0)
        self.assertEqual(await in_force("LU", "Standard"), 17.0)
        self.assertEqual(await in_force("MT", "Standard"), 18.0)
        self.assertEqual(await in_force("FI", "Standard"), 25.5)

    async def test_books_differ_by_country(self):
        EuVatRate = get_model("EuVatRate")
        books = {c.country.iso_alpha_2(): c.tier for c in self.categories if c.category == "Books"}

        async def book_rate(cc):
            return (await EuVatRate.rate_in_force(self.eu[cc].id, books[cc])).rate

        self.assertEqual(await book_rate("DE"), 7.0)
        self.assertEqual(await book_rate("FR"), 5.5)
        self.assertEqual(await book_rate("IE"), 0.0)
