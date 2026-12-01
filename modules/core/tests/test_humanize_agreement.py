# SPDX-License-Identifier: Apache-2.0
"""The server and the browser read an unlabelled identifier the same way.

When a field declares no `description=`, both sides fall back to humanizing its name: the
engine's `humanize_name` (error messages, composed labels) and the browser's `humanizeName`
(on-the-fly column headers, client-side validation). They share a generated word list, but
the algorithm around it is written twice. Both are held to core/tests/humanize_cases.json —
this file the engine, app/src/utils/fieldLabel.agreement.test.js the browser — so a change on
one side fails the other's suite instead of one field reading two ways.
"""

import json
import os

from fullfinity.engine.fields import humanize_name
from fullfinity.engine.testing import TestCase

CASES = json.load(open(os.path.join(os.path.dirname(__file__), "humanize_cases.json"), encoding="utf-8"))


class HumanizeAgreementTest(TestCase):
    async def test_every_case(self):
        self.assertTrue(CASES["cases"], "the shared fixture has no cases")
        wrong = [
            f"{case['name']!r}: expected {case['expect']!r}, got {got!r}"
            for case in CASES["cases"]
            if (got := humanize_name(case["name"])) != case["expect"]
        ]
        self.assertEqual(wrong, [], "\n  ".join(["humanize_name disagrees with the fixture:", *wrong]))
