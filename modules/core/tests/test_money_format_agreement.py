# SPDX-License-Identifier: Apache-2.0
"""The server writes an amount exactly as the client does — one fixture, both formatters.

An amount is formatted in three places: the server's `format_monetary` (PDFs, emails, the
portal, messages), the app's `formatMoney`, and the islands' `window.fullfinity.formatMoney`.
Three implementations of one rule drift, and none of them raises when it does — a cart line an
island redraws simply stops matching the total the server printed beside it. So the answers
live in ONE file, `money_format_cases.json`, which this test and the client's
`formatMoney.agreement.test.js` both read: change the rule on one side and the other side's
suite fails.

The rule they pin: the currency owns its symbol, its side and its decimals; the READER'S
LANGUAGE owns the decimal mark, the thousands separator and the grouping.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_money_format_agreement
"""
import json
from pathlib import Path

from fullfinity.engine.template_compiler import currency_display_dict, format_monetary
from fullfinity.engine.testing import TestCase

CASES = json.loads((Path(__file__).parent / "money_format_cases.json").read_text(encoding="utf-8"))


class TestMoneyFormatAgreement(TestCase):
    async def test_every_shared_case(self):
        self.assertGreater(len(CASES["cases"]), 10)
        for case in CASES["cases"]:
            currency = CASES["currencies"][case["currency"]]
            locale = CASES["locales"][case["locale"]]
            got = format_monetary(
                case["value"], currency, case.get("show_symbol", True), locale=locale,
            )
            self.assertEqual(got, case["expected"], case)

    async def test_the_currency_carries_no_punctuation(self):
        """What a currency hands a formatter is its symbol, side and rounding — nothing that
        could compete with the reader's separators."""
        self.assertEqual(
            set(currency_display_dict({"symbol": "€", "position": "Before", "rounding": 0.01})),
            {"symbol", "position", "rounding"},
        )

    async def test_the_locale_must_be_answered(self):
        """Forgetting the reader used to print US punctuation for everyone, silently."""
        with self.assertRaises(TypeError):
            format_monetary(1.0, CASES["currencies"]["EUR"])  # noqa — deliberately missing
