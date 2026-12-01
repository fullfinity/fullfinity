# SPDX-License-Identifier: Apache-2.0
"""A company always has a base currency — `create_database` guarantees it.

The bootstrap company is inserted by raw SQL with no currency column, and `country_code`
is optional at every layer of database creation (its own default is None, and the CLI and
e2e scripts call `create_database` without it). So the currency used to stay NULL for the
life of the database whenever no country was chosen, leaving the company with nothing to
value in: no entry to book against, no rate to convert a foreign bill at.

`create_database` now resolves the country's currency when a country was given and falls
back to USD when one wasn't. This pins that, on a database created the bare way the test
harness creates it (no `country_code`).
"""

from fullfinity.engine.base import get_model, get_user_company
from fullfinity.engine.testing import TestCase


class CompanyBaseCurrencyTest(TestCase):

    async def test_the_bootstrap_company_has_a_base_currency(self):
        company = await get_user_company(None)
        assert company, "every database has a company"

        await company.fetch_related("currency")
        assert company.currency is not None, (
            "a database created without a country must still give its company a base "
            "currency — USD is the documented fallback"
        )

    async def test_the_base_currency_is_active(self):
        """A base currency the switcher cannot offer is no better than none.

        Currencies ship inactive apart from USD; `Company.update` enables whichever one
        becomes a base currency, so the assignment at creation time must leave it usable.
        """
        company = await get_user_company(None)
        await company.fetch_related("currency")

        Currency = get_model("Currency")
        currency = await Currency.filter(id=company.currency_id).include_archived().first()
        assert currency and currency.active, (
            "the company's base currency should be enabled, not left inactive"
        )
