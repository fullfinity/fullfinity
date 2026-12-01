# SPDX-License-Identifier: Apache-2.0
"""How a number reads on a server-rendered surface.

A PDF, a portal page and an email all format their figures in Python, and all three used
Python's `f"{n:,}"` — which can only ever produce American punctuation. So a German customer's
invoice printed 1,234.56 where it should read 1.234,56, and an Indian one printed 10,000,000
where the app (which had already been fixed) showed 1,00,00,000: a document whose words were
translated and whose numbers were not.

These pin the two halves of the fix — the grouping primitive, and the rule about who owns
which property: every piece of PUNCTUATION (decimal mark, thousands separator, group sizes)
is the reader's language; a currency contributes only its symbol, side and decimals.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_number_locale
"""

from fullfinity.engine.template_compiler import (
    DEFAULT_NUMBER_LOCALE,
    format_monetary,
    format_number,
    group_digits,
    number_locale,
)
from fullfinity.engine.testing import TestCase


#: A language that points with a comma and groups with a period.
GERMAN = {"decimal_separator": ",", "thousands_separator": ".", "grouping": "3"}
#: A language that groups in the South Asian lakh/crore pattern.
INDIAN = {"decimal_separator": ".", "thousands_separator": ",", "grouping": "3;2"}

USD = {"symbol": "$", "position": "Before", "rounding": 0.01}
EUR = {"symbol": "€", "position": "After", "rounding": 0.01}


class TestGroupDigits(TestCase):
    """The grouping primitive — the twin of the client's `groupDigits`."""

    async def test_western_grouping(self):
        self.assertEqual(group_digits("1234567", ",", "3"), "1,234,567")

    async def test_lakh_crore_grouping(self):
        """One crore: a group of three, then twos."""
        self.assertEqual(group_digits("10000000", ",", "3;2"), "1,00,00,000")
        self.assertEqual(group_digits("12345678", ",", "3;2"), "1,23,45,678")
        self.assertEqual(group_digits("100000", ",", "3;2"), "1,00,000")

    async def test_short_numbers_are_untouched(self):
        self.assertEqual(group_digits("100", ",", "3"), "100")
        self.assertEqual(group_digits("1000", ",", "3;2"), "1,000")

    async def test_sign_is_preserved(self):
        self.assertEqual(group_digits("-1234567", ",", "3"), "-1,234,567")
        self.assertEqual(group_digits("-12345678", ",", "3;2"), "-1,23,45,678")

    async def test_malformed_patterns_fall_back_to_threes(self):
        """A bad `grouping` must degrade to the Western default, never raise mid-render."""
        for pattern in ("", None, "0", "abc", "3;x"):
            self.assertEqual(group_digits("1234567", ",", pattern), "1,234,567")

    async def test_no_separator_returns_digits_unchanged(self):
        self.assertEqual(group_digits("1234567", ""), "1234567")


class TestNumberLocale(TestCase):
    """Resolving a Language into the three punctuation properties."""

    async def test_none_is_us_english(self):
        self.assertEqual(number_locale(None), DEFAULT_NUMBER_LOCALE)

    async def test_reads_a_language_record(self):
        language = await get_model_language("en-IN")
        self.assertEqual(number_locale(language)["grouping"], "3;2")

    async def test_blank_properties_fall_back(self):
        """A row with empty punctuation must not render `None` into a document."""
        self.assertEqual(
            number_locale({"decimal_separator": "", "thousands_separator": None, "grouping": ""}),
            DEFAULT_NUMBER_LOCALE,
        )


class TestFormatNumber(TestCase):
    """Plain numbers — quantities, weights, counts. No currency speaks for them, so all
    three properties are the reader's."""

    async def test_defaults_to_us_english(self):
        self.assertEqual(format_number(1234567.5, 2), "1,234,567.50")

    async def test_german_punctuation(self):
        self.assertEqual(format_number(1234567.5, 2, locale=GERMAN), "1.234.567,50")

    async def test_indian_grouping(self):
        self.assertEqual(format_number(10000000, 2, locale=INDIAN), "1,00,00,000.00")

    async def test_trimmed_fallback_uses_the_locale_point(self):
        """The no-precision path trims trailing zeros — and must trim the LOCALE's decimal
        mark, not a hardcoded period, or a German render leaves a dangling comma."""
        self.assertEqual(format_number(8.5, locale=GERMAN), "8,5")
        self.assertEqual(format_number(8.0, locale=GERMAN), "8")
        self.assertEqual(format_number(1234567, locale=GERMAN), "1.234.567")

    async def test_precision_from_rounding_step_is_unaffected(self):
        self.assertEqual(format_number(8.333333, rounding=0.01), "8.33")

    async def test_empty_and_non_numeric_are_passed_through(self):
        self.assertEqual(format_number(None), "")
        self.assertEqual(format_number(""), "")
        self.assertEqual(format_number("abc"), "abc")


class TestMonetaryLocaleSplit(TestCase):
    """The ownership rule: all punctuation from the reader's language; the symbol, its side
    and the decimals from the currency."""

    async def test_the_language_punctuates_every_currency(self):
        """A euro amount points with a period for an English reader and a comma for a German
        one: the separators describe how the PERSON writes a number. (They used to come from
        the currency, so an English-language Irish invoice printed €18,40.)"""
        self.assertEqual(format_monetary(1234567.5, EUR, locale=None), "1,234,567.50 €")
        self.assertEqual(format_monetary(1234567.5, EUR, locale=GERMAN), "1.234.567,50 €")
        self.assertEqual(format_monetary(1234567.5, EUR, locale=INDIAN), "12,34,567.50 €")

    async def test_group_sizes_come_from_the_language(self):
        """An en-IN reader sees a USD total in lakh/crore."""
        self.assertEqual(format_monetary(12345678, USD, locale=None), "$12,345,678.00")
        self.assertEqual(format_monetary(12345678, USD, locale=INDIAN), "$1,23,45,678.00")

    async def test_an_explicit_none_is_us_english(self):
        """`locale=None` is the answer for text with no reader of its own."""
        self.assertEqual(format_monetary(31390.0, USD, locale=None), "$31,390.00")
        self.assertEqual(format_monetary(1234567.5, None, locale=None), "1,234,567.50")


async def get_model_language(code):
    """The seeded Language row for a code, read past the archived/active filter."""
    from fullfinity.engine.base import elevate, get_model

    with elevate():
        return await get_model("Language").filter(code=code).include_archived().first()
