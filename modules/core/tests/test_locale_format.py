# SPDX-License-Identifier: Apache-2.0
"""A public page writes dates and numbers in the READER's locale and time zone.

The page language (which translation) and the formatting locale (how a date is written) are
separate: an Australian on an English-only site must read "10 Nov 2026", not the US
"Nov 10, 2026", and an Indian reader groups 1,23,45,678 — whether or not a Language record
exists for their region. And 23:30 UTC is already tomorrow in Sydney.

Run: ./fullfinity-server -c config.yaml test --module core -k test_locale_format
"""

from datetime import date, datetime, timedelta, timezone

from fullfinity.engine.locale_format import (
    accept_language_tags,
    format_date,
    format_datetime,
    formatting_locale,
    number_locale_for,
    relative_date,
    resolve_timezone,
)
from fullfinity.engine.jinja_filters import match_accept_language
from fullfinity.engine.testing import TestCase


class TestLocaleFormat(TestCase):
    async def test_accept_language_is_ordered_by_weight(self):
        self.assertEqual(
            accept_language_tags("fr;q=0.5, en-AU, en;q=0.9, de;q=0, *"), ["en-au", "en", "fr"]
        )
        self.assertEqual(accept_language_tags(None), [])

    async def test_formatting_locale_is_the_readers_region_of_the_page_language(self):
        self.assertEqual(formatting_locale("en", ["en-au", "en"]), "en_AU")
        self.assertEqual(formatting_locale("en", ["fr-fr", "en-in"]), "en_IN", "skips other languages")
        self.assertEqual(formatting_locale("de", ["en-us"]), "de", "never a different language")
        self.assertEqual(formatting_locale("en", ["en-zz-nonsense"]), "en")
        self.assertEqual(formatting_locale("en-GB", []), "en_GB")

    async def test_regional_dates(self):
        d = date(2026, 11, 10)
        self.assertEqual(format_date(d, "en_US"), "Nov 10, 2026")
        self.assertEqual(format_date(d, "en_AU"), "10 Nov 2026")
        self.assertEqual(format_date(d, "de_CH"), "10.11.2026")

    async def test_regional_numbers(self):
        self.assertEqual(number_locale_for("en_IN")["grouping"], "3;2")
        self.assertEqual(number_locale_for("de_CH")["thousands_separator"], "’")
        self.assertEqual(number_locale_for("en_US"), {"decimal_separator": ".", "thousands_separator": ",", "grouping": "3"})

    async def test_datetimes_shift_into_the_readers_zone_but_dates_do_not(self):
        sydney = resolve_timezone("Australia/Sydney")
        late = datetime(2026, 11, 10, 23, 30)  # naive UTC, as stored
        self.assertEqual(format_date(late, "en_AU", sydney), "11 Nov 2026")
        self.assertEqual(format_date(late, "en_AU", None), "10 Nov 2026")
        self.assertEqual(format_date(date(2026, 11, 10), "en_AU", sydney), "10 Nov 2026")
        self.assertIn("10:30", format_datetime(late, "en_GB", sydney))

    async def test_unknown_time_zone_is_ignored(self):
        self.assertIsNone(resolve_timezone("Mars/Olympus"))
        self.assertIsNone(resolve_timezone("x" * 200))

    async def test_relative_date(self):
        now = datetime(2026, 11, 10, 12, 0, tzinfo=timezone.utc)
        recent = relative_date(datetime(2026, 11, 10, 9, 0), "en_AU", now=now)
        self.assertIn(">3 hours ago</time>", recent)
        self.assertIn('datetime="2026-11-10T09:00:00Z"', recent)
        old = relative_date(datetime(2026, 9, 1, 9, 0), "en_AU", now=now)
        self.assertIn(">1 Sept 2026</time>", old, "past a week, the date")

    async def test_match_accept_language_still_picks_the_offered_language(self):
        class _Lang:
            def __init__(self, code):
                self.code = code

        en, fr = _Lang("en"), _Lang("fr")
        self.assertIs(match_accept_language("en-AU,fr;q=0.5", [fr, en]), en)
        self.assertIs(match_accept_language("de,fr;q=0.8", [fr, en]), fr)
        self.assertIsNone(match_accept_language("en;q=0", [en]))
