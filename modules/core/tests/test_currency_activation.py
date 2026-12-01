# SPDX-License-Identifier: Apache-2.0
"""
Currencies ship inactive; they get enabled on use (assigned as a company's base
currency) or explicitly. Verifies the seed default and the auto-activation.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module core -k test_currency_activation
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestCurrencyActivation(TestCase):
    async def test_only_common_currency_seeds_active(self):
        Currency = get_model("Currency")
        active = await Currency.filter(active=True).all()
        active_names = sorted(c.name for c in active)
        # USD is the system default and ships enabled.
        self.assertIn("USD", active_names)
        # Currencies ship INACTIVE and only turn on when put to use (assigned as a company's
        # base currency). A demo install activates a handful that way — e.g. a European
        # subsidiary company makes EUR active — but the seed never ships the whole ISO set
        # enabled: the active set stays a tiny fraction of the >100 seeded. (The activation-on-
        # use mechanism itself is covered by test_assigning_currency_to_company_activates_it.)
        total = await Currency.filter(active__in=[True, False]).count()
        self.assertGreater(total, 100, "full ISO currency set should still be seeded")
        self.assertLess(
            len(active_names), 20,
            f"currencies ship OFF by default — only in-use ones should be active, got {active_names}",
        )

    async def test_assigning_currency_to_company_activates_it(self):
        Currency = get_model("Currency")
        Company = get_model("Company")

        gbp = await Currency.filter(name="GBP").include_archived().first()
        self.assertIsNotNone(gbp)
        self.assertFalse(gbp.active, "precondition: GBP starts inactive")

        company = await Company.create(
            name="Sterling Ltd",
            identifier="test_currency_activation_co",
            currency=gbp,
        )
        self.assertIsNotNone(company)

        gbp_after = await Currency.filter(name="GBP").include_archived().first()
        self.assertTrue(gbp_after.active, "assigning GBP as base currency should enable it")

    async def test_updating_company_currency_activates_it(self):
        Currency = get_model("Currency")
        Company = get_model("Company")

        usd = await Currency.filter(name="USD").first()
        company = await Company.create(
            name="Switcher Inc",
            identifier="test_currency_switch_co",
            currency=usd,
        )

        jpy = await Currency.filter(name="JPY").include_archived().first()
        self.assertFalse(jpy.active, "precondition: JPY starts inactive")

        await company.update(currency=jpy)

        jpy_after = await Currency.filter(name="JPY").include_archived().first()
        self.assertTrue(jpy_after.active, "switching base currency to JPY should enable it")
