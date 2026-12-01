# SPDX-License-Identifier: Apache-2.0
"""Rates carry FORWARD from their own date, and never backwards.

A rate holds from the day it is recorded until a newer one supersedes it — that is why a
weekend or a holiday is priced by Friday's number. A date earlier than every rate on file is
a different thing: nothing was ever recorded for it, and reaching back to the oldest row
would make one rate cover dates it never applied to, so a single row would silently value
documents from any point in the past.

Unanswered is therefore the honest result, and it is `None` rather than 1.0 — 1.0 is a number
nobody measured, it asserts the two currencies trade at par, and it multiplies in silence, so
a foreign document dated before the first rate booked at par and looked entirely correct. The
fix for a back-dated document is one rate row dated on or before it; carry-forward covers
every date after.
"""

from datetime import date, timedelta

from fullfinity.engine.base import elevate, get_model, get_user_company, readable_date
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.testing import TestCase


class RateCarriesForwardOnlyTest(TestCase):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        cls.company = await get_user_company(None)
        await cls.company.fetch_related("currency")
        with elevate():
            cls.foreign = await (
                Currency.filter(name__neq=cls.company.currency.name)
                .include_archived()
                .first()
            )
            if cls.foreign and not cls.foreign.active:
                await cls.foreign.update(active=True)

    async def test_a_rate_holds_until_a_newer_one_supersedes_it(self):
        CurrencyRate = get_model("CurrencyRate")
        older = date.today() - timedelta(days=10)
        newer = date.today() - timedelta(days=2)
        await CurrencyRate.create(
            currency=self.foreign.id, company=self.company.id, rate=0.75, date=older
        )
        await CurrencyRate.create(
            currency=self.foreign.id, company=self.company.id, rate=0.90, date=newer
        )

        self.assertEqual(
            await CurrencyRate.get_rate(self.foreign.id, self.company.id, date.today()),
            0.90,
            "the most recent rate on or before the date answers",
        )
        self.assertEqual(
            await CurrencyRate.get_rate(
                self.foreign.id, self.company.id, newer - timedelta(days=1)
            ),
            0.75,
            "and a date the newer rate does not yet cover is still answered by the older one",
        )

    async def test_a_date_before_every_rate_is_unanswered_never_carried_back(self):
        CurrencyRate = get_model("CurrencyRate")
        first_day = date.today() - timedelta(days=10)
        await CurrencyRate.create(
            currency=self.foreign.id, company=self.company.id, rate=0.75, date=first_day
        )

        self.assertIsNone(
            await CurrencyRate.get_rate(
                self.foreign.id, self.company.id, first_day - timedelta(days=1)
            ),
            "the oldest rate must not reach back over a date it never applied to",
        )

    async def test_the_error_names_the_earliest_rate_so_the_DATE_is_diagnosable(self):
        """The fix is a rate row, and the message has to say which date needs one."""
        CurrencyRate = get_model("CurrencyRate")
        first_day = date.today() - timedelta(days=10)
        await CurrencyRate.create(
            currency=self.foreign.id, company=self.company.id, rate=0.75, date=first_day
        )
        too_early = first_day - timedelta(days=5)

        with self.assertRaises(UserError) as caught:
            await CurrencyRate.get_rate(
                self.foreign.id, self.company.id, too_early, required=True
            )

        message = str(caught.exception)
        # Both dates are written the reader's way, not as ISO text.
        self.assertIn(
            readable_date(too_early), message, "the message must name the date that is short"
        )
        self.assertIn(
            readable_date(first_day), message, "and the earliest on file, so the gap is obvious"
        )
        self.assertNotIn(str(too_early), message, "never the raw ISO form")
