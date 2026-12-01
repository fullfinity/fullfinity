# SPDX-License-Identifier: Apache-2.0
"""The server and the browser agree on which form tabs are exactly one list.

Both read core/tests/tab_list_cases.json: this file holds the engine's
`sole_embedded_list` to it, app/src/utils/tabRowCount.agreement.test.js holds the
browser's `soleEmbeddedList`. The browser puts the list's count on the tab; the engine's
gate refuses a count field that repeats it — so the two must mean the same tabs.
"""

import json
import os

from fullfinity.engine.tab_lists import sole_embedded_list
from fullfinity.engine.testing import TestCase

CASES = json.load(open(os.path.join(os.path.dirname(__file__), "tab_list_cases.json"), encoding="utf-8"))


class TabListAgreementTest(TestCase):
    async def test_every_case(self):
        self.assertTrue(CASES["cases"], "the shared fixture has no cases")
        wrong = [
            f"{case['name']}: expected {case['expect']!r}, got {got!r}"
            for case in CASES["cases"]
            if (got := sole_embedded_list(case["tab"], CASES["kinds"])) != case["expect"]
        ]
        self.assertEqual(wrong, [], "\n  ".join(["sole_embedded_list disagrees with the fixture:", *wrong]))
