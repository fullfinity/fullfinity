# SPDX-License-Identifier: Apache-2.0
"""A count reads the same in the server's `t_plural` and the islands' `tPlural` — one fixture.

The server picks a plural form through Babel, a public page's island through
`Intl.PluralRules`; both read CLDR, and both look the form up under the English plural plus a
separator plus the category. If the separator or a category disagreed, a translated count would
read correctly on one side and wrongly on the other, and nothing would raise. So the answers
live in ONE file, `plural_cases.json`, which this test and the islands'
`tPlural.agreement.test.js` both read.

Run with:
    ./fullfinity-server -c config.yaml test --module core -k test_plural_agreement
"""
import json
from pathlib import Path
from unittest import mock

from fullfinity.engine import i18n
from fullfinity.engine.testing import TestCase

CASES = json.loads((Path(__file__).parent / "plural_cases.json").read_text(encoding="utf-8"))


class TestPluralAgreement(TestCase):
    async def test_the_key_format_is_the_shared_one(self):
        self.assertEqual(i18n.PLURAL_KEY_SEPARATOR, CASES["separator"])
        self.assertEqual(i18n.plural_key(CASES["other"], "few"),
                         CASES["other"] + CASES["separator"] + "few")

    async def test_every_language_puts_each_count_in_the_shared_category(self):
        self.assertGreater(len(CASES["categories"]), 10)
        for case in CASES["categories"]:
            self.assertEqual(i18n.plural_category(case["lang"], case["count"]), case["category"],
                             case)

    async def test_every_message_reads_the_shared_answer(self):
        for case in CASES["messages"]:
            with mock.patch.object(i18n, "current_language", return_value=case["lang"]), \
                    mock.patch("fullfinity.engine.ormcache.translation_cache.get",
                               return_value=case["translations"] or None):
                got = i18n.t_plural(CASES["one"], CASES["other"], case["count"])
            self.assertEqual(got, case["expected"], case)
