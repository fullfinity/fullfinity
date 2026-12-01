# SPDX-License-Identifier: Apache-2.0
"""Avatar initials: one rule, both sides, pinned to one fixture.

The web client's `initialsOf` reads `initials_cases.json` too (its own test), so the two
implementations cannot disagree without one of the two tests failing. They used to: five
copies, and "Amir (Acme Tools)" was "AA" on the kiosk and "A(" in the back office.
"""

import json
from pathlib import Path

from jinja2 import Environment

from fullfinity.engine.initials import initials_of
from fullfinity.engine.testing import TestCase

_CASES = json.loads((Path(__file__).parent / "initials_cases.json").read_text())["cases"]


class InitialsTest(TestCase):
    def test_every_shared_case(self):
        got = {name: initials_of(name) for name, _ in _CASES}
        self.assertEqual(got, {name: expected for name, expected in _CASES})

    def test_fallback_when_nothing_is_left(self):
        self.assertEqual(initials_of("---", "?"), "?")
        self.assertEqual(initials_of(None, "?"), "?")

    def test_templates_get_the_same_rule(self):
        from fullfinity.engine.jinja_filters import install_display_filters

        env = Environment()
        install_display_filters(env)
        render = env.from_string("{{ name|initials }}").render
        self.assertEqual(render(name="Amir (Acme Tools)"), "AT")
