# SPDX-License-Identifier: Apache-2.0
"""A TextArea's `counter` names a counter that exists.

A misspelled counter ("smss") would show nothing under the field and raise nothing, so the
value is checked against the closed list (TEXT_COUNTERS) when the view is saved.

Run: ./fullfinity-server -c config.yaml test --module core -k test_text_counter_prop
"""

from fullfinity.engine.base import UserError
from fullfinity.engine.testing import TestCase
from fullfinity.engine.view_prop_schema import TEXT_COUNTERS, validate_properties


class TextCounterPropTest(TestCase):
    async def test_known_counters_are_accepted(self):
        for counter in TEXT_COUNTERS:
            validate_properties({"widget": "TextArea", "counter": counter}, element_type="field")
        validate_properties({"widget": "TextArea", "counter": "characters", "counterLimit": 160}, element_type="field")

    async def test_an_unknown_counter_is_refused(self):
        with self.assertRaises(UserError):
            validate_properties({"widget": "TextArea", "counter": "smss"}, element_type="field")
