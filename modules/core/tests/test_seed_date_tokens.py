# SPDX-License-Identifier: Apache-2.0
"""The relative-date token in seed and demo data: `@today` / `@now` plus offsets.

Pinned because the wrong spelling raised nothing: `m` meant MONTHS, so a demo visit written
`@now-80m` (eighty minutes) loaded six years in the past and an on-site timer read 58,000
hours. A bare `m` is now refused; months are `mo`, minutes `min`.
"""

from datetime import date, datetime, timedelta, timezone

from dateutil.relativedelta import relativedelta

from fullfinity.engine.base import ValidationError
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import resolve_seed_date


def _utc_today():
    # `@today` is the UTC date, like `@now` — never the server's local date.
    return datetime.now(timezone.utc).date()


class SeedDateTokenTest(TestCase):
    async def test_bare_m_is_refused_naming_both_spellings(self):
        for token in ("@now-80m", "@today-3m", "@today-1y+2m"):
            with self.assertRaises(ValidationError) as caught:
                resolve_seed_date(token)
            message = str(caught.exception)
            self.assertIn("min", message)
            self.assertIn("mo", message)

    async def test_minutes_and_months_are_explicit(self):
        before = datetime.now(timezone.utc)
        stamp = datetime.fromisoformat(resolve_seed_date("@now-80min"))
        self.assertLess(abs((before - timedelta(minutes=80)) - stamp), timedelta(seconds=5))
        self.assertEqual(resolve_seed_date("@today-3mo"), (_utc_today() - relativedelta(months=3)).isoformat())

    async def test_time_units_need_a_datetime(self):
        # A plain date has no hours.
        for token in ("@today-2h", "@today-30min"):
            with self.assertRaises(ValidationError):
                resolve_seed_date(token)

    async def test_today_with_hours_is_a_time_of_day(self):
        # On a date-and-time field `@today` is midnight, so `+9h` is 09:00 — a demo shift on
        # the hour, which `@now` (whatever the clock read at install) never gives.
        midnight = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        self.assertEqual(
            datetime.fromisoformat(resolve_seed_date("@today-2d+9h", as_datetime=True)),
            midnight - timedelta(days=2) + timedelta(hours=9),
        )
        self.assertEqual(
            datetime.fromisoformat(resolve_seed_date("@today+17h+30min", as_datetime=True)),
            midnight + timedelta(hours=17, minutes=30),
        )

    async def test_other_units_unchanged(self):
        self.assertEqual(resolve_seed_date("@today-45d"), (_utc_today() - timedelta(days=45)).isoformat())
        self.assertEqual(resolve_seed_date("@today+2w"), (_utc_today() + timedelta(weeks=2)).isoformat())
        self.assertEqual(
            resolve_seed_date("@today-1y+15d"),
            (_utc_today() - relativedelta(years=1) + timedelta(days=15)).isoformat(),
        )
