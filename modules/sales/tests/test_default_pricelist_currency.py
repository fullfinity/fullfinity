# SPDX-License-Identifier: Apache-2.0
"""The shipped `default_pricelist` must quote in the company's own currency.

`data/data.yaml` authors the seed in USD because `Pricelist.currency` is required and the
seed loader cannot resolve "the installing company's currency" at parse time. The module's
`post_install` re-points it afterwards. Without that, a database created for any other
country quotes in a currency it does not trade in — `SaleOrder.currency` is
`related_field="pricelist__currency"`, and `get_default_pricelist()` hands the shipped seed
to every company that has no pricelist of its own.
"""

from fullfinity.engine.base import elevate, get_model, get_user_company
from fullfinity.engine.testing import TestCase

from fullfinity.modules.sales import _align_default_pricelist_currency


class DefaultPricelistCurrencyTest(TestCase):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        cls.company = await get_user_company(None)
        # Currencies other than USD ship inactive; a base currency is enabled when it is
        # assigned, so enable these two directly for the stand-ins below.
        with elevate():
            cls.inr = await Currency.filter(name="INR").include_archived().first()
            cls.eur = await Currency.filter(name="EUR").include_archived().first()
            for currency in (cls.inr, cls.eur):
                if currency and not currency.active:
                    await currency.update(active=True)

    async def _seed(self):
        Pricelist = get_model("Pricelist")
        return await Pricelist.filter(identifier="default_pricelist").include_archived().first()

    async def test_install_leaves_the_seed_matching_the_company_currency(self):
        """The invariant the install hook exists to produce, checked on the real install."""
        await self.company.fetch_related("currency")
        assert self.company.currency is not None, (
            "every company gets a base currency at database creation — the country's when "
            "one was chosen, USD otherwise"
        )

        seed = await self._seed()
        assert seed, "the shipped default_pricelist should exist on every install"
        assert seed.currency_id == self.company.currency.id, (
            "the seeded pricelist should quote in the company's own currency, not the USD "
            "the YAML is authored in"
        )

    async def test_align_repoints_a_usd_seed_at_a_non_usd_company(self):
        """The case the bug produced: an INR company quoting in USD."""
        assert self.inr, "INR ships in the currency seed"
        Currency = get_model("Currency")
        usd = await Currency.filter(name="USD").include_archived().first()

        seed = await self._seed()
        original_company_currency = self.company.currency_id
        original_seed_currency = seed.currency_id
        try:
            await self.company.update(currency=self.inr.id)
            await seed.update(currency=usd.id)

            await _align_default_pricelist_currency()

            realigned = await self._seed()
            assert realigned.currency_id == self.inr.id, (
                "post_install should re-point the USD seed at the company's currency"
            )
        finally:
            await self.company.update(currency=original_company_currency)
            await seed.update(currency=original_seed_currency)

    async def test_align_leaves_a_deliberately_chosen_currency_alone(self):
        """A re-install must not walk over a currency someone has since chosen."""
        assert self.inr and self.eur, "INR and EUR ship in the currency seed"

        seed = await self._seed()
        original_company_currency = self.company.currency_id
        original_seed_currency = seed.currency_id
        try:
            await self.company.update(currency=self.inr.id)
            await seed.update(currency=self.eur.id)

            await _align_default_pricelist_currency()

            untouched = await self._seed()
            assert untouched.currency_id == self.eur.id, (
                "only the untouched USD seed is realigned — a chosen currency is kept"
            )
        finally:
            await self.company.update(currency=original_company_currency)
            await seed.update(currency=original_seed_currency)
